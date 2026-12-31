# inferenceKit

> **状态:实验阶段。** `0.1.0` 已有 launcher / Feature Registry / 内置 feature 注入。默认不启用优化。尚未发布到 PyPI，用 `pip install .` 安装。

面向 SGLang / vLLM 的**非侵入式分级优化套件**:以包装 exec 的方式接入,在不 fork 引擎、不改用户启动命令语义的前提下,通过分级开关统一编排启动加速。

```bash
inferencekit sglang serve --model-path deepseek-ai/DeepSeek-V3 --tp 8
```

inferenceKit 自己不吃任何 flag —— `argv[1:]` 整个就是引擎命令,原样透传;所有配置走 `IK_*` 环境变量。

内置 feature:

- **`access_log_filter`(level 1)** —— 让指定 endpoint 不出现在 HTTP access log 里。`IK_ACCESS_LOG_FILTER_ENDPOINTS=/health,/metrics` 给出逗号分隔的路径列表,**无默认值**——不配置就什么都不屏蔽。条目必须以 `/` 开头(否则丢弃并在 Summary 里告警);两个引擎都不展开通配符,含 `*`/`?` 的条目按字面匹配并告警;sglang 下 `/` 是所有路径的前缀,会屏蔽全部 access log(告警)。sglang ≥ 0.5.8 注入 `--uvicorn-access-log-exclude-prefixes`(**前缀**匹配,`/health` 同时覆盖 `/health_generate`);vLLM ≥ 0.16.0 注入 `--disable-access-log-for-endpoints`(**精确路径**匹配)。以下情况记为 SKIPPED 并写明原因,绝不注入:版本过旧、版本无法探测、边界版本的预发布构建(如 `0.5.8rc1`,可能早于该 flag 合入,注入会让引擎启动失败)、用户已自行传入同名 flag(含 vLLM 的 `--disable-uvicorn-access-log`)、vLLM 侧设置了日志配置文件(`--log-config-file` 或 `VLLM_LOGGING_CONFIG_PATH`,vLLM 优先用配置文件而忽略该 flag)。

- **`observability`(level 2,仅 sglang)** —— 一个 feature、四个信号,`IK_OBSERVABILITY=1`(或 `IK_ALL>=2`)启用,每个信号一个开关:`IK_TRACE`、`IK_FPM`、`IK_KV_EVENTS`、`IK_METRICS`。未设置的信号只有 `IK_METRICS` 默认开启,其余默认关闭。exec 期注入该信号的启动 flag(`--enable-trace` + OTLP endpoint、`--enable-forward-pass-metrics`、`--kv-events-config`、`--enable-metrics`),用户已自行传入的 flag 保留、不重复注入;进程内通过 `sglang.srt.plugins` 挂钩子:trace 信号下把请求 root span 归一为 `chat {model}` 并补 gen_ai 属性、按 trace id 比例采样(`IK_TRACE_SAMPLER_ARG`,默认 0.1)、只为带 `traceparent` 的请求产 span(`IK_TRACE_REQUIRE_HEADER_KEEP_INTERNAL=1` 保留引擎内部上下文的 tracing)、记录 first_token 事件、请求结束时输出一行带 trace_id 的 JSONL、把客户端 `x-request-id` 写到 root span;FPM 信号下只让 attention-CP rank 0 发布、跳过没有 `seq_lens_cpu` 的 decode batch。`IK_FASTAPI_TELEMETRY=off|header`(默认 `off`)控制 FastAPI 原生 HTTP 层 telemetry;sglang ≥ v0.5.22 在构造 app 时已自行关闭该 telemetry,IK 会直接改写其运行中 app 的配置,两种模式在各版本上语义一致。每个信号声明自己的依赖包,注入前在引擎环境里探测;缺包只跳过该信号,并在 Summary 里给出 `pip install` 命令。详见 `inferencekit --help`。

## 交付形态(镜像内预装目录 + 共享目录 + `PYTHONPATH`)

wheel 是纯 Python 的 `py3-none-any`、零运行时依赖。发布镜像(`Dockerfile`)在构建期就把它装成
可直接挂载的目录,交付不修改引擎镜像:

1. 把镜像里的 `/ik` 拷进投递目录:`COPY --from=<image> /ik <dir>`(或 `cp -a`)。
2. 引擎容器注入 `PYTHONPATH=<dir>`,launcher 在引擎自己的解释器里运行。

镜像构建期已经做完 `pip install --no-deps --target` 与 shim 覆盖,消费侧不需要 pip、
不需要 python,也不会出现"装完忘了覆盖 console script"的半坏状态。wheel 本身仍在
`/wheel/`,要自己装的人可以直接用。

**为什么覆盖 console script。** `bin/inferencekit` 由 pip 在**安装期**生成(wheel 里没有这个
文件),shebang 是**安装解释器的绝对路径**;投递目录进入另一个容器后该路径不存在,脚本无法
执行。shim 去掉这个绑定,改用调用方自己的 `python3`。

**两个入口等价。** `<dir>/bin/inferencekit`(shim)与 `python3 -m inference_kit` 都走
`inference_kit/__main__.py`,在运行环境(≥3.9)的解释器里运行。shim 只做四件事:选解释器
(`IK_PYTHON`,默认 `python3`,必须是单个可执行名或路径,不带参数)、定位并校验安装根、
校验 `PYTHONPATH` 含 `<dir>`(缺失即报错退出)、打一行诊断(`IK_QUIET=1` 关闭)。
它不改写 `PYTHONPATH`、不 `cd`、不写任何文件。

- shim 必须以**真实路径**调用:经符号链接调用时 `$0` 解析到链接所在目录,会报
  "is not an inference-kit install root"。
- 两个入口都以 cwd 为 `sys.path[0]`(`-m` 的语义),cwd 下若存在同名 `inference_kit`
  目录会遮蔽投递目录里的包。

**产物可移植性。** `inference_kit/` 与 `*.dist-info` 是纯 Python 或纯数据,跨容器安全;
`bin/inferencekit` 的 shebang 不可移植,所以构建期就把它换成了 shim。

- **entry point 照常工作**:挂载目录里的 `.dist-info` 随 `PYTHONPATH` 进入运行环境的
  `sys.path`,SGLang 插件入口无需装进 engine 环境即可被发现。**`.dist-info` 必须随包投递**
  —— `inference_kit.__version__` 从安装元数据读取,漏拷会让 launcher 在导入时直接报
  `PackageNotFoundError`;`sglang.srt.plugins` 入口同样不会被发现。不要在 engine 环境重复
  安装,避免出现两份 dist-info 引起歧义。
- **只读挂载无影响**:launcher 与 shim 都不写包目录。

## Configuration file

`IK_*` settings can also live in a TOML file — the same keys the env vars
use, explicit env vars always winning:

- `IK_CONFIG_FILE=<path>` pins an explicit file; otherwise
  `inferencekit.toml` / `.inferencekit.toml` / `pyproject.toml` (with a
  `[tool.inferencekit]` table) is searched from the working directory
  upward, first hit wins.
- Python ≥ 3.11 needs nothing; on 3.9/3.10 install the optional parser:
  `pip install inference-kit[toml]` (without it the file is ignored with a
  warning).

```toml
# inferencekit.toml
level = 1                          # IK_ALL

[features.python_pipe_size]
enabled = true                     # IK_PYTHON_PIPE_SIZE
size-bytes = "64k"                 # IK_PYTHON_PIPE_SIZE_BYTES
```

Feature plugins declare their own file keys via `registry.register(...,
params={"file-key": "IK_VAR"})`; unknown sections and keys warn and are
ignored.

The staged `/ik` directory carries no extras (`pip install --no-deps`
skips them), so an engine image on Python 3.9/3.10 that should honour the
file needs `tomli` added to the directory as well.

## 两支柱

| 支柱 | 职责 | 状态 |
|---|---|---|
| **accelerator** | 启动加速:编译缓存复用、加载旋钮编排、阶段重叠、CUDA graph 捕获裁剪 | 第二、三阶段 |
| **topology aware** | 节点内 GPU↔NUMA↔NIC 亲和 + 集群级放置与源选择 | 第四阶段 |

## 设计文档

| 文档 | 内容 |
|---|---|
| [docs/FEATURES.md](docs/FEATURES.md) | **feature 插件编写指南** —— `IK_EXTENSION_DIR` 外部插件、gate 链、合并规则 |
| [docs/DEPENDENCIES.md](docs/DEPENDENCIES.md) | **依赖结构** —— 运行期只用标准库,开发期只加 Ruff |

两个值得先读的结论:

- **权重加载的收益天花板约 3x。** 实测显示权重加载做到 10x 时端到端只有 2.9x —— 存在约 18-21s 与存储无关的固定开销(JIT 编译 + CUDA graph capture + warmup)。
- **SGLang 已有官方插件框架**(entry-point + hook registry),所以内置 feature 不需要 `sitecustomize` 劫持这类方案。唯一的例外是 SGLang 在 `SGLANG_TRACE_ASYNC=1` 下 spawn 出来的 trace exporter 子进程:它只构造 TracerProvider、从不加载插件,官方扩展点到不了它;`observability` 因此随 wheel 附带一个只做 gate 与链式转发的根级 `sitecustomize.py`(`inference_kit/_startup.py`),只在 `observability` 启用且 trace 信号开启时生效,绝不抛错,并继续加载发行版自带的 `sitecustomize`。

## 相关项目

本仓是**三级注入链**的第二、三级(容器启动期 + 引擎运行期)。

- **Pod 准入期 webhook**(独立仓) —— 第一级:Pod 准入期注入。`CAP_SYS_RESOURCE`、NUMA 调度 annotations、`resources` 整数化、`command` 前缀。**exec 包装器物理上做不到这些** —— 容器内的进程无法给自己加 capability,调度 annotation 也必须早于调度器
- [RoleBasedGroup (RBG)](https://github.com/sgl-project/rbg) —— K8s 上的推理工作负载编排
- [Patio](../)(同仓) —— 运行期管控 sidecar(LoRA、metrics、router 注册)。inferenceKit 管启动期,Patio 管运行期

## License

Apache License 2.0
