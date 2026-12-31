"""Publish Forward Pass Metrics from attention-CP rank 0 only.

With ``--enable-prefill-cp --attn-cp-size N`` the scheduler runs one process
per CP rank. They are replicas of one batch: all have ``attn_tp_rank == 0``
and ``dp_rank == 0``, so all N pass upstream's ``_init_fpm`` gate and bind
the same IPC endpoint ``<ipc>.0``. Concurrent binds race for it: some
schedulers die on ``ZMQError: Address already in use`` and the survivors
leave several publishers on one endpoint name. Upstream's own KV-events
gate already
excludes ``attn_cp_rank != 0``; this feature lends ``_init_fpm`` the same
condition until the engine carries it.

The wrapper leaves CP ranks 1..N-1 exactly as upstream leaves any
non-publishing rank (``scheduler.enable_fpm = False``) and defers everything
else to the original, so versions and topologies without attention CP run
upstream code untouched.

Where the attention-CP placement is read differs by engine version: v0.5.21+
exposes ``get_parallel()``, v0.5.13-v0.5.20 keep the ranks on the scheduler's
ParallelState (``scheduler.ps``). Both are tried at call time, the context
accessor first. A version offering neither is left on upstream behaviour —
with one stderr line, because that engine still has the crash.
"""

from __future__ import annotations

import importlib
import inspect
import sys

from inference_kit.registry import ApplyResult, Context

TARGET_MODULE = "sglang.srt.managers.scheduler_components.metrics_reporter"
TARGET_METHOD = "_init_fpm"


def _owner(module):
    for value in vars(module).values():
        if inspect.isclass(value) and TARGET_METHOD in vars(value):
            return value
    return None


def _cp_placement(reporter, get_parallel):
    """``(attn_cp_size, attn_cp_rank)`` for this scheduler process, or None."""
    scheduler = getattr(reporter, "scheduler", None)
    candidates = []
    if get_parallel is not None:
        try:
            candidates.append(get_parallel())
        except Exception:  # noqa: BLE001 - context not published here
            pass
    candidates += [scheduler, getattr(scheduler, "ps", None)]
    for candidate in candidates:
        cp_size = getattr(candidate, "attn_cp_size", None)
        cp_rank = getattr(candidate, "attn_cp_rank", None)
        if cp_size is not None and cp_rank is not None:
            return cp_size, cp_rank
    return None


def apply(ctx: Context) -> ApplyResult:
    try:
        module = importlib.import_module(TARGET_MODULE)
    except ImportError as exc:
        return ApplyResult(applied=False, note=f"sglang not importable ({exc})")

    owner = _owner(module)
    if owner is None:
        return ApplyResult(applied=False, note=f"sglang version lacks {TARGET_METHOD}")
    original = owner.__dict__[TARGET_METHOD]
    if getattr(original, "_ik_fpm_cp_gate", False):
        return ApplyResult(applied=True, note="already applied")
    try:
        already_gated = "attn_cp_rank" in inspect.getsource(original)
    except (OSError, TypeError):
        # Compiled module: assume the engine still lacks the gate.
        already_gated = False
    if already_gated:
        return ApplyResult(applied=False, note="engine's _init_fpm already gates on attn_cp_rank")
    get_parallel = original.__globals__.get("get_parallel")

    def gated_init_fpm(self, *args, **kwargs):
        placement = _cp_placement(self, get_parallel)
        if placement is None:
            sys.stderr.write(
                "[inference-kit] fpm_cp_gate: warning — cannot read attn_cp_rank /"
                " attn_cp_size on this sglang version; FPM gate left to the engine\n"
            )
            return original(self, *args, **kwargs)
        cp_size, cp_rank = placement
        if cp_size > 1 and cp_rank != 0:
            self.scheduler.enable_fpm = False
            return
        return original(self, *args, **kwargs)

    gated_init_fpm._ik_fpm_cp_gate = True  # type: ignore[attr-defined]
    setattr(owner, TARGET_METHOD, gated_init_fpm)
    return ApplyResult(
        applied=True,
        note="FPM publisher gated to attn_cp_rank 0 under attention context parallelism",
    )
