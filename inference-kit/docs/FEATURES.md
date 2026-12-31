# inference-kit extension 编写指南

extension 让加速能力(feature)不必进入 inference-kit 主仓库:把 extension 模块放进一个目录,设
`IK_EXTENSION_DIR` 指向它,inference-kit 就会在启动时加载它。extension 与内置 feature 使用完全
相同的编程模型——同一套 gate 链(`IK_<NAME>` 开关 → 引擎匹配 → level)、同一套合并规则
(用户显式值优先)、同一个 Feature Summary。

> 术语:本文的「extension」是 inference-kit 自身的加载机制,注册的是 inference-kit
> feature。它与 vLLM / SGLang 引擎生态的 plugin(entry-point 包)是两回事——后者的观测与
> 门禁见 Feature Summary 的 `ENGINE PLUGINS` 段(设计见
> `docs/superpowers/specs/2026-10-14-engine-plugin-gating-design.md`)。

## 快速开始

```bash
# 1. 写一个 extension(注册一个 exec 期 feature)
cat > /opt/ik-plugins/my_cache.py <<'EOF'
from inference_kit import registry
from inference_kit.engines import SGLANG
from inference_kit.registry import Injection


def plan(ctx):
    return Injection(
        env={"SGLANG_CACHE_DIR": "/mnt/cache"},
        note="compile cache on local NVMe",
    )


registry.register(
    "my_cache",
    level=2,
    engines=(SGLANG,),
    plan=plan,
)
EOF

# 2. 通过 wrapper 启动
IK_EXTENSION_DIR=/opt/ik-plugins IK_ALL=2 inferencekit sglang serve --model-path ... --tp 8
```

## extension 目录约定

- `IK_EXTENSION_DIR` 是 `os.pathsep` 分隔(Linux 下 `:`)的**绝对路径**列表;按出现顺序
  加载,目录内按文件名排序。
- 每个目录的顶层条目中,`*.py` 文件和含 `__init__.py` 的包是 extension;`_`/`.` 开头的条目
  被跳过(放 helper、数据文件)。
- extension 目录**不会**被加入 `sys.path`——目录里名为 `sglang.py` 的文件不会遮蔽真正的
  sglang 包。包内相对 import 正常工作。
- 重复出现的目录(规范化后相同)只加载一次;目录按出现顺序处理。
- 目录本身的配置错误(相对路径、不存在、无法列出)会记为该目录的失败并出现在 Feature
  Summary 的 `EXTENSIONS` 段——单目录出错不影响其余目录的 extension 加载。

## 契约

1. **import 即注册。** 模块体在 import 时调用 `inference_kit.registry.register(...)`,
   除注册外顶层不得有任何副作用(不打印、不 patch、不启线程)。内置 feature 就是这么
   写的,`inference_kit/features/*.py` 可作参考。
2. **两类通道任选其一**,与内置 feature 相同:
   - `plan(ctx) -> Injection`:launcher 期产出 env/argv 增量(exec 通道);
   - `apply(ctx) -> ApplyResult`:引擎进程内 monkey-patch(in-process 通道)。

   `ctx.env` 是进程环境;exec 路径上 `ctx.argv` 是用户命令,in-process 路径上恒为空
   (in-process feature 只能依赖 env 判定)。
3. **`name` 即开关。** `name="my_cache"` 对应 `IK_MY_CACHE=0/1` 与 Summary 条目。
   保留名 `all` / `wrapped` / `dry_run` / `extension_dir` 会被拒绝(它们是框架自身的
   开关);与已注册 feature 重名同样被拒绝。
4. **失败必须可见。** extension import 失败、注册 0 个 feature、保留名/重名冲突,都会记为
   该 extension 的失败并出现在 Feature Summary 的 `EXTENSIONS` 段,其余 extension 照常加载。引擎进程
   内不重复打印加载失败——launcher 的 Summary 已在同一 stderr 上报告过。
   极少数情况下两边环境可能不一致——extension 在 launcher 进程 import 成功、却在某个引擎子进程
   import 失败——引擎侧的那次失败不会在任何地方报告;这是"按进程数去重"的既定取舍。
5. **信任模型。** extension 代码会在 launcher 进程和**每一个引擎进程**里执行。
   `IK_EXTENSION_DIR` 是与 `pip install` 同级的部署配置,不是安全边界——只加载你信任的
   目录。
6. **可选:声明依赖。** `register(..., requires={"<import 名>": "<pip 安装 spec>"})`,例如
   `{"zmq": "pyzmq"}`、`{"prometheus_client": "prometheus-client"}`。框架在 feature 运行前
   于**当前解释器**做存在性检查:只定位模块,不执行 import——带点的名字(如
   `opentelemetry.sdk.trace`)也不会导入其父包,launcher 因此不会执行引擎代码。exec 通道只在
   launcher 探测一次;in-process 通道在 launcher(用于 Summary)和每个引擎进程里各探测一次。
   适用于 feature 会让引擎 import 某个可选包的场景——用户自建的引擎镜像可能没装,引擎会在
   启动后因 import 失败而退出。只有在父包 `__init__` 执行后才存在的名字(动态生成的 `__path__`、
   `sys.modules` 别名如 `os.path`)无法被定位,会被判为缺失。
   缺包时:exec 通道在 Feature Summary 记为 SKIPPED 并加一条 WARNINGS
   (含 `pip install` 命令),不注入任何 flag;in-process 通道记为 `NOT applied`。引擎不会因
   缺包在启动时崩溃。用户写 `IK_<NAME>=0` 可让该 feature 不再探测、不再告警。
   探测反映 launcher 所在解释器的环境:跨环境交付(`pip install -t` + `PYTHONPATH`)下
   launcher 与引擎共用 `sys.path`,结果一致;launcher 单独装在另一个环境、不与引擎共享
   site-packages 时,探测结果不代表引擎环境,此时应把 inference-kit 装进引擎环境
   (`IK_<NAME>=1` 只跳过 level 检查,不跳过探测)。

## 加载时机

- launcher:引擎识别成功后、任何判定之前加载;unrecognized 命令不加载(原样透传,
  也不打 `IK_WRAPPED` 标记)。
- 引擎进程:sglang 插件入口在 `IK_WRAPPED=1`(即经由 wrapper 启动)时加载同一批
  目录,随后与内置 feature 走同一 gate 链。`IK_EXTENSION_DIR` 随 exec 继承,无需额外
  配置。

## 引擎插件观测与门禁（exec 期，框架级）

vLLM / SGLang 的社区插件（entry-point 包）在 `ep.load()` 之前都要过引擎自己的白名单
（`VLLM_PLUGINS` / `SGLANG_PLUGINS`）。launcher 恰好在这道过滤之前注入 env，于是：

- **观测**：用 `importlib.metadata` 零执行枚举已装插件（绝不 `ep.load()`），呈现在
  Feature Summary 的 `ENGINE PLUGINS` 段；
- **阻断**：`IK_ENGINE_PLUGINS_BLOCK=<names>`（用户手势）与已启用 feature 的
  `conflicts_plugins` 声明取并集，把"枚举 − 阻断"作为白名单注入，让引擎自己的过滤器
  拦下被阻断者。用户已设引擎白名单 → 完全让位仅警告；无任何请求 → 零注入（exec env
  与裸 wrapper 字节级一致）。

机制是框架基础设施，不是 feature：没有总开关，feature 表达插件策略的唯一途径是
`conflicts_plugins`，且只在该 feature 自身 gate 链通过时生效（功能正交）。

坑与边界：SGLang 空串白名单 = 全加载（vLLM 恰相反，空串 = 全禁），故 SGLang 空结果注入
占位名 `-`、白名单恒保留 `inference_kit` 自我豁免；`VLLM_PLUGINS` 为扁平名单，与被
保留插件同名的 endpoint 插件会因被点名而变为可加载（警告呈现）。

Summary 把白名单够不到的阻断请求单独列在 `ENGINE PLUGINS` 的 unreachable 小节，而不是
混进 warnings：一个名字同时被 `SGLANG_PLATFORM` 选中，或它还装在引擎不经白名单就加载的
分组里（如 `vllm.logits_processors`）。`sglang.serve_backends` 只在被 `--model-type`
选中时加载，不选中即引擎默认，因此只观测不阻断。

## 场景预设（具名清单 + 验证档，框架级）

`IK_ALL` 的档位是一种匿名的组手势——语义是"我能接受多大风险"，不指向任何部署，且
单调嵌套（O2 ⊃ O1），表达不了跨档位的任意组合。场景层把它泛化为一个**具名清单**，
并附上这份清单验证时的档位：

- **定义与分发**：`registry.define_scenario(name, features, level=N)` 注册一份 feature
  名单（空清单合法 = 全关基线）及其验证档位；与 `register` 同渠道——feature 模块顺手
  定义，框架不内置任何场景（场景是田野经验，不是框架意见）。
- **激活**：`IK_SCENARIO=<name>`。场景是一个 **(池, 验证档)** 二元组：非成员是硬边界
  （`IK_ALL` 调不进界外），成员按 `level <= 有效档位` 判定；有效档位 = 显式 `IK_ALL`
  （env 优先于配置文件），否则取场景的验证档——默认状态复现验证现场，成员中高于验证档
  的部分是余量，只由显式提高档位解锁。优先级链：`IK_<NAME>=0/1` > `IK_SCENARIO` >
  `IK_ALL`；引擎硬门谁都绕不过。
- **`IK_ALL=0` 是"默认零"而非"绝对零"**：档位永远是最底层回退轴，显式手势
  （`IK_<NAME>=1` / `IK_SCENARIO`）照常穿越——与上文 `IK_ENGINE_PLUGINS_BLOCK`
  同一裁决家族。风险上限的兜底是可见性（Summary 头部的档位来源 + 每条启停归因），
  不是阻断。
- **静态完整性是一个事务**：场景点名了未注册的 feature，或成员不支持当前引擎，属于
  部署漂移——launcher 拒绝启动（exit 78），in-process 通道降级为警告并回到档位轴，
  永不 raise。未知场景名则是软的：警告并回退档位轴，launch 不会因此失败。
- **配置文件**：顶层 `scenario = "<name>"` 键等价于 `IK_SCENARIO`；只定义场景、不注册
  feature 的模块同样是合法的 extension 模块。

边界：场景不携带行为（没有 plan/apply）、不嵌套、单场景；场景定义必须位于 exec 与
in-process 两条路径共同 import 的模块（feature 模块天然满足）。与引擎门禁零耦合：场景
启用的 feature 的 `conflicts_plugins` 自动流入阻断名单。

## 注入优先序

多个 feature 向同一个 env key 注入不同值时，裁决是显式契约而非 import 顺序的副产品：
in-tree feature > 外部 extension（按 `IK_EXTENSION_DIR` 目录顺序）> 目录内字典序。注册
顺序即注入顺序，先注册者胜；冲突警告点明双方的来源类别（in-tree feature / extension），
被丢弃的一方不改写胜出者的值。

## sglang Envs default 槽位注入（进程内，embedded 场景的 env 通道）

嵌入 SGLang 而不经 launcher（Ray Engine、批量推理）时 exec 半没有进程可跑，in-process
插件通道就是全部。对"sglang 配置类环境变量"，这条通道有一个结构性缝：sglang 的
`EnvField.get()` **每次访问先读 `os.environ`，未设才回退 `field.default`**，因此
in-process feature 只钉 default 槽位、**不写 `os.environ`**：

- **用户显式值结构性优先**——优先级是引擎自己 `get()` 的读取顺序，不靠我们写对守卫；
  用户事后 `field.set()` 写的还是 env，同样压过 default；
- `is_set()` 保持诚实，`ps`/env dump 无污染，子进程环境零外溢；
- 每个引擎进程（scheduler 子进程含内）各自 register → 各自重钉，spawn 继承无关紧要。

**逐变量核对清单**（每个想走这条缝的变量必须过，无一刀切）：① 字段在 Envs 注册表
（`getattr` 守卫接住字段消失 → not-applied 退场）；② 消费点晚于 `register()`；
③ default 是 plain 值非 callable。已知不可达：`SGLANG_PLUGINS`（读取先于任何插件代码，
见上文引擎插件门禁）、import 期消费的字段、注册表之外的裸读残留。

首个客户：`mm_skip_compute_hash`（level 2）——把 `SGLANG_MM_SKIP_COMPUTE_HASH` 的
default 钉成 True。取舍：省掉 tokenizer 事件循环上对大特征张量的逐项 hash CPU，代价是
放弃多模态缓存复用（每项拿新身份，processor/radix 缓存无法跨请求命中）——一次性/嵌入
负载几乎不重用输入，正中靶心；重复输入的在线服务应保持关闭。两个消费点均在请求期晚读
（`multimodal/processors/hash_executor.py`、`multimodal/cache/identity.py`）。
embedded 激活手势：`IK_<NAME>=1 IK_WRAPPED=1`（worker 继承的 pod 环境，Ray 零改动）。
