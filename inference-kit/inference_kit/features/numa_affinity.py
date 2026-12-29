"""NUMA affinity — pin engine worker processes to their GPU's NUMA node.

Research verdict (reference/sglang-plugin.md §numa, vLLM 0.19.2 source, pod
experiments on sglang 0.5.18): the engines own this mechanism, so this
feature never binds anything itself. What it does is dispatch on the
installed engine version:

* **SGLang** — releases since 0.5.10 already bind scheduler processes to
  their GPU's NUMA node (``SGLANG_AUTO_NUMA_BIND`` was wired in and
  defaulted on in 0.5.18; before that it binds on NVIDIA platforms with
  no switch at all). There is no flag worth adding, so the sglang half
  only contributes a reminder line to the Feature Summary — including
  upgrade advice for pre-0.5.10 releases, which have no NUMA mechanism
  at all.
* **vLLM** — ``--numa-bind`` exists since 0.19.2 but defaults off. That is
  the one real gap, closed by exec-time argv injection.

Why not the layers below: PyTorch has no per-worker affinity hook — the
GPU-to-process mapping is engine-private, and post-import binding loses to
SGLang's numactl exec-prefix anyway. The engine plugin channels cover the
wrong version ranges (SGLang's plugin framework arrived in 0.5.11, *after*
its auto-bind; vLLM's plugin loads post-import and would have to replicate
the engine's probe/degradation ladder).

Old or unidentifiable engines get a SkipFeature reason instead of an
injected flag — never pass an engine a flag it may not understand.
"""

from __future__ import annotations

import shutil
from glob import glob

from inference_kit.engines import SGLANG, VLLM, installed_version
from inference_kit.registry import Context, Injection, SkipFeature, register
from inference_kit.version import parse_version

NAME = "numa_affinity"

#: sglang releases where scheduler-NUMA binding exists, and where it is on
#: by default (SGLANG_AUTO_NUMA_BIND wired in #30394, live in 0.5.18).
SGLANG_BINDING_SINCE = (0, 5, 10)
SGLANG_DEFAULT_ON_SINCE = (0, 5, 18)

#: vLLM release where ``--numa-bind`` appeared; it still defaults off.
VLLM_NUMA_BIND_SINCE = (0, 19, 2)

#: Every vLLM flag in this area — any of them set means the user already
#: made the NUMA decision themselves.
VLLM_NUMA_FLAGS = ("--numa-bind", "--numa-bind-nodes", "--numa-bind-cpus")

#: The engine's own switch for its auto-bind. A user who turned it off has
#: made a choice; this feature's contract is "the user's explicit value
#: wins", so it must not re-enable the engine's mechanism either.
SGLANG_AUTO_BIND_SWITCH = "SGLANG_AUTO_NUMA_BIND"

_FALSE = frozenset({"0", "false", "no", "off"})


def _plan_sglang(ctx: Context, version: str | None) -> Injection:
    parsed = parse_version(version)

    if parsed is None:
        raise SkipFeature(
            "cannot determine the sglang version; releases since "
            "0.5.10 already bind NUMA themselves — nothing injected, "
            "check your release"
        )

    if parsed >= SGLANG_DEFAULT_ON_SINCE:
        if ctx.env.get(SGLANG_AUTO_BIND_SWITCH, "").strip().lower() in _FALSE:
            raise SkipFeature(
                f"{SGLANG_AUTO_BIND_SWITCH}=0 disables sglang's own "
                f"auto-bind; inference-kit will not re-enable it"
            )
        raise SkipFeature(
            f"sglang {version} auto-binds scheduler processes to their "
            f"GPU's NUMA node by default ({SGLANG_AUTO_BIND_SWITCH} "
            f"default on); nothing to add"
        )

    if parsed >= SGLANG_BINDING_SINCE:
        raise SkipFeature(
            f"sglang {version} binds scheduler processes to their GPU's "
            f"NUMA node on NVIDIA platforms; nothing to add"
        )

    raise SkipFeature(
        f"sglang {version} predates NUMA binding (added in 0.5.10); "
        f"upgrade to 0.5.18+ for automatic binding"
    )


def _numactl_available() -> bool:
    return shutil.which("numactl") is not None


def _numa_node_count() -> int:
    return len(glob("/sys/devices/system/node/node[0-9]*"))


def _plan_vllm(ctx: Context, version: str | None) -> Injection:
    for flag in VLLM_NUMA_FLAGS:
        if ctx.argv_has_flag(flag):
            raise SkipFeature(f"{flag} already set by user; not overriding it")

    parsed = parse_version(version)
    if parsed is None:
        raise SkipFeature(
            "cannot determine the vllm version; --numa-bind exists since "
            "0.19.2 — nothing injected rather than pass a flag the engine "
            "may not understand"
        )

    if parsed < VLLM_NUMA_BIND_SINCE:
        raise SkipFeature(
            f"vllm {version} has no --numa-bind (added in 0.19.2); upgrade "
            f"to enable worker NUMA binding"
        )

    if not _numactl_available():
        # vLLM execs its workers through numactl, so without the binary the
        # flag is inert — a reminder beats a no-op injection.
        raise SkipFeature(
            "numactl not found; vLLM's NUMA binding runs workers through "
            "numactl, so install it to make --numa-bind effective"
        )

    if _numa_node_count() < 2:
        raise SkipFeature(
            "single NUMA node; binding workers to their GPU's node would change nothing"
        )

    return Injection(
        argv=("--numa-bind",),
        note=f"vllm {version}: --numa-bind worker NUMA binding",
    )


def plan(ctx: Context) -> Injection:
    version = installed_version(ctx.engine)
    if ctx.engine == VLLM:
        return _plan_vllm(ctx, version)
    return _plan_sglang(ctx, version)


FEATURE = register(
    NAME,
    level=2,  # memory binding is a trade-off, so it must never switch itself on
    engines=(SGLANG, VLLM),
    plan=plan,
    cost="none",
)
