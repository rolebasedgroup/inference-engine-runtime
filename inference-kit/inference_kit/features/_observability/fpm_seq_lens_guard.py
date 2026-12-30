"""Keep Forward Pass Metrics from crashing on decode batches without ``seq_lens_cpu``.

``_build_scheduled_request_metrics`` walks ``batch.seq_lens_cpu`` on decode
batches. The engine treats that field as an optional mirror: merging a
relay-staged spec batch drops it to ``None``, and the first decode batch that
reaches the publisher raises ``TypeError: 'NoneType' object is not iterable``
and takes the scheduler down (a pd-disaggregation decode dies in its warmup).

The wrapper skips the emission for exactly those batches and says so once per
process. The device timer settles its intervals itself, so the GPU time of a
skipped batch is carried into the next report. Engines whose own metrics code
already copes with the missing mirror are left alone.
"""

from __future__ import annotations

import importlib
import inspect
import re
import sys

from inference_kit.registry import ApplyResult, Context

TARGET_MODULE = "sglang.srt.managers.scheduler_components.metrics_reporter"
TARGET_METHOD = "_emit_forward_pass_metrics"
BUILDER_METHOD = "_build_scheduled_request_metrics"

NONE_CHECK = re.compile(r"seq_lens_cpu\s*(is\s+(?:not\s+)?None|or\b)")


def _owner(module):
    for value in vars(module).values():
        if inspect.isclass(value) and TARGET_METHOD in vars(value):
            return value
    return None


def _handles_missing_mirror(owner):
    for name in (TARGET_METHOD, BUILDER_METHOD):
        try:
            source = inspect.getsource(getattr(owner, name))
        except (OSError, TypeError, AttributeError):
            continue
        if NONE_CHECK.search(source):
            return True
    return False


def apply(ctx: Context) -> ApplyResult:
    try:
        module = importlib.import_module(TARGET_MODULE)
    except ImportError as exc:
        return ApplyResult(applied=False, note=f"sglang not importable ({exc})")

    owner = _owner(module)
    if owner is None:
        return ApplyResult(applied=False, note=f"sglang version lacks {TARGET_METHOD}")
    original = owner.__dict__[TARGET_METHOD]
    if getattr(original, "_ik_fpm_seq_lens_guard", False):
        return ApplyResult(applied=True, note="already applied")
    if _handles_missing_mirror(owner):
        return ApplyResult(
            applied=False, note="engine's FPM metrics code already handles a missing seq_lens_cpu"
        )
    warned = []

    def guarded_emit(self, batch, result=None):
        mode = getattr(batch, "forward_mode", None)
        if getattr(batch, "seq_lens_cpu", None) is None and mode is not None and mode.is_decode():
            if not warned:
                warned.append(True)
                sys.stderr.write(
                    "[inference-kit] fpm_seq_lens_guard: warning — skipping FPM emission for a"
                    " decode batch whose seq_lens_cpu is None (the engine would raise here)\n"
                )
            return None
        return original(self, batch, result)

    guarded_emit._ik_fpm_seq_lens_guard = True  # type: ignore[attr-defined]
    setattr(owner, TARGET_METHOD, guarded_emit)
    return ApplyResult(
        applied=True, note="FPM emission skipped for decode batches without seq_lens_cpu"
    )
