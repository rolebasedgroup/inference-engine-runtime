# Patio 事件回调语义与 FPM 观测平面设计

| 项 | 内容 |
| --- | --- |
| 状态 | draft（讨论稿） |
| 日期 | 2026-11-19 |
| 关联提案 | [Proposal 0014: Event Handling and Callback Mechanism](https://github.com/rolebasedgroup/inference-engine-runtime/pull/10) |
| 设计参照 | [NVIDIA OpenEngine](https://github.com/ai-dynamo/openengine)（采纳设计思想，不接入其协议） |
| 范围 | 在 0014 事件机制之上补齐操作语义契约；引入 SGLang Forward Pass Metrics 作为观测数据源；统一配置解析 |

## 1. 背景与定位

### 1.1 现状问题

Patio 当前是 K8s sidecar 形态的引擎管理面运行时（LoRA 热加载、指标归一化、拓扑注册），存在两类问题：

**结构问题**（0014 已诊断并给出机制方案）：

- 启动、心跳、关停是三条独立代码路径，写同一份 router 状态；
- SGLang/vLLM 差异散落在 4 处 if/else 工厂（`engine/base.py`、`topo/factory.py`、`metrics/engine_metric_rules.py`、`config.py`）；
- 用户无法仅通过配置调整启动/关停/hook 行为。

**语义问题**（0014 未覆盖，本文补齐）：

- 回调只有"幂等可重试"约束，没有终态分类：编排系统无法区分"进行中 / 重试中 / 永久失败"；
- 没有身份围栏：引擎崩溃重启后，旧的生命周期操作可能作用于新实例；
- 没有能力声明：vLLM unregister 未实现这类缺口只能运行时撞见；
- 负载与排空判定依赖轮询 /metrics，滞后且不精确。

### 1.2 与 OpenEngine 的关系

OpenEngine 定义了引擎与客户端/分布式框架之间的 vendor-neutral gRPC 运行时契约
（`Inference` 数据面 + `Control` 控制面）。**本设计不接入该协议**，而是化用其设计思想：

1. **契约先行**：先定义引擎无关的操作语义，再让各引擎写翻译层；
2. **注册机制取代 if/else**：引擎差异收敛到 adapter，调度代码引擎无关；
3. **身份围栏 + 幂等终态**：操作绑定实例身份，重放幂等，终态恰好一次；
4. **发现优于复制配置**：能力与拓扑在线声明，不靠 DNS/配置推导猜测；
5. **显式非目标 + 渐进演进**：契约一次画全，实现分阶段点亮。

### 1.3 与 0014 的关系

0014 提供**执行骨架**（start/end/hook 入口、signal 匹配、串行执行、重试、清除），
本文提供**操作语义**（标准回调目录、终态契约、围栏规则）与**观测数据源**（FPM）。
两者拼成三层：

```
执行骨架（0014）        executor：signal 匹配、串行、重试、清除
        ↑ 绑定
操作契约（本文 §3）     标准回调目录：名字 + 语义 + 终态 + 所需能力
        ↑ 实现
引擎翻译（0014 adapter） sglang/vllm 各自实现目录中的操作
```

这正是 OpenEngine "client / 契约 / adapter" 三层结构在 Patio 单进程内的内化。

## 2. 总体架构：三个平面、两条循环

```
┌─ Patio sidecar 进程 ────────────────────────────────────────────┐
│                                                                 │
│  观测平面（async，连续）      事件平面（串行，signal 驱动）        │
│  ┌──────────────────┐       ┌──────────────────────────┐        │
│  │ FPM subscriber    │       │ event executor            │        │
│  │  ZMQ SUB ────────►│ 快照  │  watch signalLabel        │        │
│  │ 归一化 LoadSnapshot│──────►│  匹配 hook → 围栏校验      │        │
│  │ worker_id/counter │       │  → 执行回调 → 终态回写     │        │
│  └──────────────────┘       │  → 清除 signal            │        │
│         ▲                   └──────────────────────────┘        │
│  API 平面：/load  /health  /lora  /info（读快照，只读）            │
│                                                                 │
│  adapters/engine/sglang（FPM + probe + LoRA + abort）            │
│  adapters/router/sglang（onboard/offboard 协议）                 │
└─────────────────────────────────────────────────────────────────┘
```

**核心纪律：观测平面永不进串行 executor。** FPM 每迭代一条消息（几十 ms 级），
subscriber 只更新共享快照；事件平面的回调与 API 平面读快照。把高频遥测塞进串行
回调队列会饿死事件执行器。

## 3. 标准回调目录（操作契约）

### 3.1 目录：借 OpenEngine Control 面作词汇表

回调名字与语义引擎无关，`events.yaml` 因此可移植——换引擎不改配置，差异全在
adapter 实现。

| 标准回调 | Control 语义来源 | 语义 | 推荐执行点 |
| --- | --- | --- | --- |
| `engine_discover` | GetServerInfo / GetModelInfo | 读取引擎身份（worker_id/boot-id）、版本、模型、并行拓扑、能力矩阵 | `start` 首位 |
| `engine_wait_ready` | Health | probe 轮询至 READY；FPM 流出现可作就绪佐证 | `start` |
| `router_onboard` | —（Patio 特有） | 向 router/proxy 注册 worker | `start` + `hook` |
| `traffic_stop` | Shutdown 的 ACCEPTED 语义 | 从 router 摘除，停止新请求准入；**不等于清理完成** | `hook` + `end` |
| `drain_wait` | Shutdown 的排空阶段 | 等待在途请求排空（判据见 §4.3） | `hook` + `end` |
| `abort_all` | Abort 的 all_requests 分支 | 强制终止全部在途请求（管理面操作，非逐请求代理） | `hook`（强制下线） |
| `lora_load` / `lora_unload` | LoadLora / UnloadLora | 幂等：已加载/已卸载 = ALREADY_DONE | `hook` |
| `lora_sync` | ListLoras + 调和 | 读期望 LoRA 集合 → diff 现状 → 逐个 load/unload 至收敛 | `hook` |
| `kv_cache_flush` | KvOptions 的管理面版本 | 清理前缀缓存（模型热更/LoRA 切换后） | `hook` |
| `engine_report_load` | GetLoad | 主动上报结构化负载快照 | `hook`（按需） |
| `kv_cache_dump` / `kv_cache_restore` | KV 面 | **占位，语义后定**；HTTP API 够不到，需引擎原生支持 | `hook`（future） |

`router_offboard` 拆为 `traffic_stop` + `drain_wait` 两个语义阶段，对应 OpenEngine
Shutdown 契约的关键区分：ACCEPTED = 停止准入，不是清理完成。拆开后：

- 编排系统可先发 `patio.com/router=offboard` 完成秒级摘流；
- drain 用独立 signal 驱动，串行 executor 不被长排空阻塞；
- `end` 链里两者兜底串联，用更短超时。

### 3.2 回调返回值契约：终态分类

回调返回四态之一，executor 统一处理：

| 终态 | 含义 | executor 动作 |
| --- | --- | --- |
| `DONE` | 本次执行完成 | 回写终态 → 清除 signal |
| `ALREADY_DONE` | 幂等重放，目标态已达成 | 同 DONE（对应 OpenEngine ALREADY_STOPPING / ALREADY_FINISHED） |
| `RETRYABLE` |  transient 失败 | 保留 signal，bounded backoff 下轮重试 |
| `PERMANENT` | 永久失败（能力缺失、前置条件不满足等） | 清除 signal + 回写失败原因，**不无限重试占用串行队列** |

### 3.3 终态回写通道

level-triggered 模型下，编排系统只看"label 还在"无法区分进行中/卡死/失败。
executor 在清除 signal 之外，向 RoleInstance annotation 回写执行状态：

```
patio.com/last-callback: router_offboard
patio.com/last-result: DONE | PERMANENT
patio.com/last-attempt: <rfc3339>
patio.com/failure-reason: <仅 PERMANENT 时>
```

对应 OpenEngine 错误契约的位置划分：**接受前**（配置校验、能力校验）用启动期
失败拒绝；**接受后**（回调执行）必须产出明确终态记录。

### 3.4 身份围栏

- `engine_discover` 记录实例身份（SGLang 场景直接用 FPM 的 `worker_id` +
  `counter_id`，见 §4.4；无 FPM 时 probe boot-id 兜底）；
- executor 执行任何生命周期回调前校验身份未变；变化则本轮作废，转 §7.5 换代恢复；
- signal 清除使用带 precondition 的 patch（resourceVersion），防与编排系统写入竞态。

### 3.5 能力声明与配置期校验

adapter 声明能力矩阵（引擎支持 × 运行时配置共同决定）：

```
supports_lora: true
supports_remove: false        # vLLM proxy 现状
supports_fpm: true | degraded # 见 §5.3
supports_abort_all: ...
```

`events.yaml` 加载时校验绑定合法性：不支持的回调绑定**在任何回调执行之前拒绝**
（如给 vLLM 配依赖 remove 的 offboard）。校验顺序：

```
配置解析（§5）→ adapter 能力声明 → events.yaml 校验 → start 链执行
```

## 4. FPM 观测平面

### 4.1 机制事实（已核实）

Forward Pass Metrics，SGLang **v0.5.13** 落地
（`sglang.srt.observability.forward_pass_metrics`）：

- Scheduler **每次迭代后通过 ZMQ PUB（IPC，per dp_rank）主动推送**结构化消息；
- 使能需引擎初始化前注入 ServerArgs：`enable_forward_pass_metrics`、
  `forward_pass_metrics_worker_id`、`forward_pass_metrics_ipc_name`；
- `wall_time` 为 CUDA event 计时的 GPU forward 真实耗时（DeviceTimer），
  排除 CPU 调度开销；overlap 模式下计时未就绪则**跳过该迭代发射**；
- PD 分离下自动读正确队列（bootstrap / prealloc / transfer queue）；
- Dynamo 侧经 `FpmEventRelay`（ZMQ→NATS）供 Planner 做性能回归；
  有跨仓 contract test 防 schema 漂移。

**对 Patio 的意义**：FPM 是引擎主动发布的本地事件流，同 Pod sidecar 直接订阅即可，
不 import 引擎、不侵入进程——打破了"真 sidecar 只能拿 HTTP API 暴露的东西"的约束。
这与 OpenEngine `GetKvEventSources` 的哲学一致：adapter 可暴露引擎原生事件源，
不必翻译一切。

### 4.2 LoadSnapshot 归一化

FPM 字段几乎 1:1 映射 OpenEngine `LoadInfo` 语义：

| FPM 字段 | LoadSnapshot 字段 |
| --- | --- |
| `scheduled.num_prefill_requests` / `num_decode_requests` | `prefill_batch_size` / `decode_batch_size` |
| `queued.num_prefill_requests` + `queued.num_decode_requests` | `queued_requests` |
| `scheduled.sum_decode_kv_tokens` | `running_tokens` |
| `scheduled.sum_prefill_kv_tokens` | `cached_kv_tokens`（prefix cache 读量） |
| `wall_time` | `forward_pass_seconds`（**超出 LoadInfo 的增量**：迭代级 GPU 性能） |
| `worker_id` / `dp_rank` / `counter_id` | 身份与序列元数据 |

暴露方式：

- `GET /load`：结构化实时快照（RBG 扩缩容、router 选路决策用）；
- Prometheus gauge：现有指标归一化管线（`RenameStandardRule`）保留，
  FPM 作为更实时的数据源接入，/metrics scrape 保留为 fallback。

### 4.3 quiescent 判定（drain 判据）

`drain_wait` 的判据从"轮询猜"升级为：**连续 N 个迭代 scheduled + queued 均为 0**
（N 可配，默认建议 3）。FPM 不可用时降级为轮询 probe，能力矩阵标记 degraded。

### 4.4 实例换代检测

`counter_id` 回零或 `worker_id` 变化 = 引擎重启换代。观测循环免费获得身份围栏
的数据源，无需自造探测机制。换代触发 §7.5 恢复流程。

### 4.5 边界与纪律

- **best-effort 语义**：FPM 静默 ≠ 引擎死亡（overlap 模式会跳过发射）。
  liveness 仍靠 engine probe；FPM 断流只降级快照新鲜度并告警；
- **版本门槛**：SGLang < v0.5.13 无 FPM 模块，回退 /metrics scrape；
- **schema 纪律**：pin schema version，Patio 侧建契约测试（学 Dynamo
  `test_fpm_contract.py`），对应 OpenEngine `schema_release` 不可变引用思想；
- **vLLM**：原生 FPM 发射目前依赖 Dynamo adapter 注入，Patio 场景先做 SGLang，
  vLLM 走 fallback，能力矩阵如实声明。

## 5. 配置设计

### 5.1 单一配置项、两个入口、一处裁决

FPM 开关是**一个配置项**，flag 与 env 是两个入口：

```python
parser.add_argument("--fpm", choices=["on", "off"], default=None)
# None = 未设置 → 落到 env → 落到默认 off
```

```
PATIO_FPM_ENABLED=true|false    # env，profile 注入主通道
--fpm on|off                    # flag，本地调试覆盖用
优先级：flag > env > default(off)
```

设计决策记录：

- **不设 `auto` 档**：开关表达运维意图（二态），探测是运行时行为。三态会把
  "意图"和"事实"混进同一配置项，制造静默降级——配置与事实不一致必须可见；
- **不用 `--fpm/--no-fpm` 双开关**：需求只是"flag 能双向覆盖 env"，一个带值
  flag 即满足；
- **默认 off**：保持现状，符合 0014 兼容承诺。

### 5.2 `on` 的语义：带校验的意图

`on` 不是"尝试订阅"，而是**声明期望并校验事实**：

1. 启动后 deadline 内必须收到 FPM 流（worker_id 匹配、counter 递增）；
2. 收不到 → 告警 + 能力矩阵标记 `supports_fpm: degraded`；
3. 依赖方（drain_wait、身份围栏）按 degraded 显式降级，降级是可见状态。

### 5.3 统一配置解析（存量问题修复）

现状两个坑，借本次统一修掉：

- `app.py` 的 `--scrape-engine-metrics` 用 `type=bool`：argparse 中
  `bool("false") == True`，传任何非空字符串都是开。改用 choices 或
  `BooleanOptionalAction`；
- `envs.py` 模块级 `os.getenv` 在 import 期冻结 env，flag 无法覆盖，单测只能
  monkeypatch。改为单一配置模型（dataclass / pydantic settings），`main()` 中
  一次性按 flag > env > default 解析，注入 adapter/executor，不再散落读取。

配置解析必须先于能力声明与 events.yaml 校验（§3.5 时序）。

## 6. ClusterEngineRuntimeProfile 协同

FPM 是**两侧开关**，profile 必须一次管两边，避免"引擎发了没人订 / Patio 订了
没人发"的半开状态。一个 profile 意图扇出到三处：

| 目标 | 注入内容 | 机制 |
| --- | --- | --- |
| 引擎容器 | `IK_FEATURE_FPM=1` | inference-kit feature 据此注入 `--enable-forward-pass-metrics` + worker_id + IPC 路径 |
| Patio 容器 | `PATIO_FPM_ENABLED=true` + socket 地址 | adapter 据此启动 FPM subscriber |
| Pod spec | ZMQ IPC 共享卷（emptyDir） | **若走 TCP localhost 则此项可省**（同 Pod 共享网络命名空间） |

两侧均复用既有配置通道：inference-kit 吃 `IK_*` env，Patio 吃 env/flag——
profile 只是用同一意图驱动两个既有通道。

**边界**：0014 non-goal 明确不改 RBG API。若 profile 现有机制支持通用 env 透传，
FPM 开关纯靠约定 env 名落地，零 CRD 改动；专用 `observability.forwardPassMetrics`
CRD 字段列为 follow-up RBG KEP，不阻塞本设计。

## 7. 端到端工作流

### 7.1 启动（start 链）

前提：inference-kit 已在 exec 前注入 FPM ServerArgs（若 profile 开启）。

```
Patio 进程启动
 1. 显式 import 可信回调模块（sglang/vllm plugins）
 2. 统一配置解析（flag > env > default）
 3. adapter 能力声明 → events.yaml 校验（名字/signal/能力绑定）
 4. start 链串行：
    engine_discover   → 身份/版本/拓扑/能力，记录 worker_id
    engine_wait_ready → probe 至 READY
    router_onboard    → 注册 worker
 5. FPM subscriber 连接（on 时），执行 §5.2 流校验
 6. 进入事件循环
```

未配置 `event_callbacks` 时保持旧启动注册行为（0014 兼容承诺）。

### 7.2 稳态

- **观测循环**（每迭代）：收 FPM → 校验身份/序列 → 更新 LoadSnapshot →
  维护 quiescent 判定与换代检测；
- **事件循环**（低频）：watch signalLabel，无 signal 空转；
- **API 平面**：/load、/health、/lora、/info 随时可读。

### 7.3 优雅下线

RBG 写 `patio.com/router=offboard`：

```
 1. executor 匹配 hook
 2. 围栏校验：worker_id/counter 与 discover 一致？不一致 → §7.5
 3. traffic_stop：router 摘除（秒级），新请求不再进入
 4. drain_wait：读快照 quiescent 判定
    排空 → DONE；超时 → 按配置继续等 / 转强制（abort_all）
 5. 终态回写 annotation
 6. 带 precondition 清除 signalLabel
 7. 引擎"可安全被杀"——杀进程是 kubelet 的事，Patio 到此为止
```

### 7.4 LoRA 期望态调和

RBG 写 `patio.com/lora=sync`（期望集合来自 CRD/annotation）：

```
lora_sync：lora_list → diff 期望集合 → 逐个 load/unload（幂等）
 全部收敛 → DONE + 终态回写 + 清 signal
 部分失败 → RETRYABLE 保留 signal 下轮续做
```

### 7.5 引擎崩溃重启（换代恢复）

```
观测循环发现 counter 回零 / worker_id 变化
 1. 快照标记 STALE，作废所有进行中的生命周期操作
 2. 正在执行的 offboard 立即中止（不得注销新实例）
 3. 重新 engine_discover → engine_wait_ready → router_onboard
 4. 残留旧 signal 按新实例身份重新评估，不盲目续跑
```

### 7.6 进程终止（end 链）

SIGTERM/SIGINT → deadline 内串行执行 end 链（traffic_stop + drain_wait 兜底，
短超时）→ 完成或超时告警 → 退出。独立心跳线程与 SIGTERM handler 按 0014 移除。

## 8. 非目标

1. 不接入 OpenEngine gRPC 协议本身，只化用其设计思想；
2. 不做数据面：不代理 Generate/推理请求，不做逐请求 abort 代理；
3. 不杀引擎进程、不管 Pod finalizer/删除顺序（kubelet/RBG 职责）；
4. 不改 RBG API / RoleInstance spec / controller 状态机（env 约定先行，
   CRD 字段为 follow-up）；
5. 不实现 kv_cache_dump/restore（占位，待引擎原生能力）；
6. 不替代现有 Prometheus 指标归一化（FPM 是补充数据源，非替代）。

## 9. 分阶段落地

| 阶段 | 内容 | 依赖 |
| --- | --- | --- |
| P1 | 统一配置解析 + `--fpm`/`PATIO_FPM_ENABLED` 开关 + bool flag 修复 | 无 |
| P2 | 0014 事件机制落地（registry/executor/adapters 拆分） | PR #10 定稿 |
| P3 | 标准回调目录 + 四态终态 + 终态回写 + 能力校验 | P2；signalLabel ABI 定稿前纳入 |
| P4 | FPM subscriber + LoadSnapshot + /load 端点 + quiescent/换代检测 | P1；SGLang ≥ v0.5.13 |
| P5 | 身份围栏接入 executor + 换代恢复流程 | P3 + P4 |
| P6 | lora_sync / kv_cache_flush / abort_all 等扩展回调 | P3；按引擎能力逐个点亮 |
| follow-up | inference-kit FPM 注入 feature；RBG profile CRD 字段 KEP | 跨仓协同 |

**ABI 提示**：signal 命名空间与终态回写格式应在 signalLabel ABI 定稿时一并确定
（P3 前置），定稿后再补语义即 breaking change。

## 10. 参考资料

- [OpenEngine 仓库](https://github.com/ai-dynamo/openengine)：
  `proto/openengine/v1/`（Control/LoadInfo/Shutdown 契约）、`docs/motivation.md`、
  `docs/api.md`
- [Proposal 0014 (PR #10)](https://github.com/rolebasedgroup/inference-engine-runtime/pull/10)
- [Dynamo SGLang Observability（FPM 章节）](https://github.com/ai-dynamo/dynamo/blob/main/docs/fern/pages/developer-guide/knowledge-base/modular-components/backends/sglang/observability.md)
- [Dynamo Forward Pass Metrics RFC](https://github.com/ai-dynamo/dynamo/blob/main/docs/fern/pages/developer-guide/knowledge-base/concepts/observability/forward-pass-metrics-rfc.md)
- [SGLang Production Metrics](https://docs.sglang.io/docs/references/production_metrics)
- [SGLang Server Arguments](https://sgl-project.github.io/advanced_features/server_arguments.html)