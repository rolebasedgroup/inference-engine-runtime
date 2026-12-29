# inference-kit feature 插件编写指南

feature 插件让加速能力(feature)不必进入 inference-kit 主仓库:把插件模块放进一个目录,设
`IK_FEATURE_DIR` 指向它,inference-kit 就会在启动时加载它。feature 插件与内置 feature 使用完全
相同的编程模型——同一套 gate 链(`IK_<NAME>` 开关 → 引擎匹配 → level)、同一套合并规则
(用户显式值优先)、同一个 Feature Summary。

> 术语:本文的「feature 插件」是 inference-kit 自身的扩展机制,注册的是 inference-kit
> feature。它与 vLLM / SGLang 引擎生态的 plugin(entry-point 包)是两回事——后者的观测与
> 门禁见 Feature Summary 的 `ENGINE PLUGINS` 段(设计见
> `docs/superpowers/specs/2026-10-14-engine-plugin-gating-design.md`)。

## 快速开始

```bash
# 1. 写一个插件(注册一个 exec 期 feature)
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
IK_FEATURE_DIR=/opt/ik-plugins IK_ALL=2 inferencekit sglang serve --model-path ... --tp 8
```

## 插件目录约定

- `IK_FEATURE_DIR` 是 `os.pathsep` 分隔(Linux 下 `:`)的**绝对路径**列表;按出现顺序
  加载,目录内按文件名排序。
- 每个目录的顶层条目中,`*.py` 文件和含 `__init__.py` 的包是插件;`_`/`.` 开头的条目
  被跳过(放 helper、数据文件)。
- 插件目录**不会**被加入 `sys.path`——目录里名为 `sglang.py` 的文件不会遮蔽真正的
  sglang 包。包内相对 import 正常工作。
- 重复出现的目录(规范化后相同)只加载一次;目录按出现顺序处理。
- 目录本身的配置错误(相对路径、不存在、无法列出)会记为该目录的失败并出现在 Feature
  Summary 的 `FEATURE PLUGINS` 段——单目录出错不影响其余目录的插件加载。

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
   保留名 `all` / `wrapped` / `dry_run` / `feature_dir` 会被拒绝(它们是框架自身的
   开关);与已注册 feature 重名同样被拒绝。
4. **失败必须可见。** 插件 import 失败、注册 0 个 feature、保留名/重名冲突,都会记为
   该插件的失败并出现在 Feature Summary 的 `FEATURE PLUGINS` 段,其余插件照常加载。引擎进程
   内不重复打印加载失败——launcher 的 Summary 已在同一 stderr 上报告过。
   极少数情况下两边环境可能不一致——插件在 launcher 进程 import 成功、却在某个引擎子进程
   import 失败——引擎侧的那次失败不会在任何地方报告;这是"按进程数去重"的既定取舍。
5. **信任模型。** 插件代码会在 launcher 进程和**每一个引擎进程**里执行。
   `IK_FEATURE_DIR` 是与 `pip install` 同级的部署配置,不是安全边界——只加载你信任的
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
  目录,随后与内置 feature 走同一 gate 链。`IK_FEATURE_DIR` 随 exec 继承,无需额外
  配置。
