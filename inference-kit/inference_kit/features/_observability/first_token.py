"""Add a ``first_token`` trace event to the request root span in SGLang.

SGLang v0.5.21 records the first-token timestamp
(``APIServerReqTimeStats.set_first_token_time``) but emits no trace event —
TTFT only surfaces as a span attribute written at request finish. This
feature hooks that setter through SGLang's native HookRegistry (AFTER) and
adds a ``first_token`` event on the root span at the moment the engine
produces the first token, so TTFT becomes a visible event anchor
(measurement_point=engine_first_token).

Why this is safe to bolt on:

* The setter's single call site runs in the tokenizer/main process, where
  the root span object is alive (``trace_ctx.root_span``); scheduler
  subprocesses pickle the context with ``root_span=None``, so the hook
  no-ops there even though it is registered in every process.
* The hook body swallows every exception: a broken span must never take
  the engine down. Returning None keeps the original result (AFTER rule).
* Version probe: the target method, HookRegistry and the perf-counter →
  realtime-ns converter must all exist, else the feature reports
  not-applied with a reason instead of raising.
* Idempotent: a second apply finds its own marked hook already registered.

The event timestamp uses ``convert_time_to_realtime_ns`` — the same
conversion the engine's own spans use — so the event lands on the root
span's realtime timeline. The TTFT attribute mirrors the engine's own
``gen_ai.latency.time_to_first_token`` (first_token_time - created_time).
"""

from __future__ import annotations

from inference_kit.registry import ApplyResult, Context

TARGET = "sglang.srt.observability.req_time_stats.APIServerReqTimeStats.set_first_token_time"

#: Mirrors SpanAttributes.GEN_AI_LATENCY_TIME_TO_FIRST_TOKEN (trace.py).
TTFT_ATTR = "gen_ai.latency.time_to_first_token"

EVENT_NAME = "first_token"


def _make_hook(convert_to_realtime_ns):
    """Build the AFTER hook; ``convert_to_realtime_ns`` is captured so the
    call path never imports sglang and tests can supply a fake."""

    def first_token_hook(result, stats, ts=None):
        try:
            trace_ctx = stats.trace_ctx
            if not getattr(trace_ctx, "tracing_enable", False):
                return None
            span = getattr(trace_ctx, "root_span", None)
            if span is None:
                return None
            first_token_time = stats.first_token_time
            attributes = {"measurement_point": "engine_first_token"}
            created_time = getattr(stats, "created_time", 0.0)
            if first_token_time and created_time:
                attributes[TTFT_ATTR] = first_token_time - created_time
            span.add_event(
                EVENT_NAME,
                attributes=attributes,
                timestamp=convert_to_realtime_ns(first_token_time),
            )
        except Exception:  # noqa: BLE001 - a broken span must not kill the engine
            pass
        return None

    first_token_hook._ik_first_token = True  # type: ignore[attr-defined]
    return first_token_hook


def _already_registered(hook_registry) -> bool:
    entries = getattr(hook_registry, "_hooks", {}).get(TARGET, ())
    return any(getattr(hook, "_ik_first_token", False) for _, hook, _ in entries)


def apply(ctx: Context) -> ApplyResult:
    try:
        from sglang.srt.observability.req_time_stats import (
            APIServerReqTimeStats,
            convert_time_to_realtime_ns,
        )
        from sglang.srt.plugins.hook_registry import HookRegistry, HookType
    except ImportError as exc:
        return ApplyResult(applied=False, note=f"sglang not importable ({exc})")

    if not callable(getattr(APIServerReqTimeStats, "set_first_token_time", None)):
        return ApplyResult(
            applied=False,
            note="sglang version lacks APIServerReqTimeStats.set_first_token_time",
        )
    if not callable(getattr(HookRegistry, "register", None)) or not hasattr(HookRegistry, "_hooks"):
        return ApplyResult(applied=False, note="sglang version lacks HookRegistry")

    if _already_registered(HookRegistry):
        return ApplyResult(applied=True, note=f"already applied (AFTER hook on {TARGET})")

    HookRegistry.register(TARGET, _make_hook(convert_time_to_realtime_ns), HookType.AFTER)
    return ApplyResult(applied=True, note=f"AFTER hook on {TARGET} (root-span event)")
