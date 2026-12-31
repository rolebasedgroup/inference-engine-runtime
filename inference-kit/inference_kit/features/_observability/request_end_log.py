"""Emit one structured JSONL line when a request finishes, bridging logs to traces.

When a request ends, SGLang v0.5.21 calls ``trace_ctx.trace_req_finish(ts,
attrs=...)`` from ``APIServerReqTimeStats.set_finished_time``
(observability/req_time_stats.py). The attrs already carry token usage
(``gen_ai.usage.*``), the request id (``gen_ai.request.id``), the finish
reason (``gen_ai.response.finish_reasons``) and the latency breakdown
(``gen_ai.latency.*``). This module registers an AFTER hook on that method
through SGLang's native HookRegistry, reads trace_id/span_id from the trace
context and the usage numbers from attrs, and prints one JSON line with fixed
fields: ``ts/level/component/x_request_id/trace_id/span_id/msg`` plus
latency/tokens. The trace_id is the bridge from the log line to its trace.

Why this is safe:

* **Two choke points, symmetric with span_semconv**: in sync mode the root
  span is finished by ``TraceReqContext.trace_req_finish`` (observability/
  trace.py); in async mode (``SGLANG_TRACE_ASYNC=1``) by
  ``TraceReqContextAsync.trace_req_finish`` (observability/trace_async.py) in
  the main/tokenizer process. The exporter process only calls ``abort()`` for
  the ``req_finish`` op, never ``trace_req_finish``, so hooking both classes
  still fires exactly once per request in the main process.
* **trace_id comes from ``root_span_context``**: ``trace_req_finish`` sets
  ``root_span`` to None but keeps ``root_span_context``, so the AFTER hook can
  still read trace_id/span_id; the async class also exposes
  ``_root_span_carrier`` (traceparent) as a fallback. Without a valid trace
  id nothing is emitted — there would be no bridge.
* **Request spans only**: the gate is ``module_name == "request"`` (sync
  class: ``self.module_name``; async class: ``self._init_args["module_name"]``).
  mooncake/hicache/thread contexts are untouched.
* The hook body swallows every exception: a failed emit must never take the
  engine down. Returning None keeps the original result (AFTER rule).
* Version probe: a missing target method or HookRegistry reports not-applied
  with a reason instead of raising.
* Idempotent: a second apply finds its own marked hook already registered.
* Bare JSONL on stdout (``print`` with flush) so a log pipeline's JSON stage
  can parse it without a logging prefix.

Emits only when tracing is enabled (the context is a TraceReqContext or its
async sibling); with tracing off the context is TraceNullContext and the hook
does not fire — no trace_id means no bridge.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from inference_kit.registry import ApplyResult, Context

TARGET = "sglang.srt.observability.trace.TraceReqContext.trace_req_finish"
ASYNC_TARGET = "sglang.srt.observability.trace_async.TraceReqContextAsync.trace_req_finish"

COMPONENT = "sglang"

#: attrs (gen_ai semconv keys) -> JSONL fields; a missing key drops its field.
_ATTR_FIELDS = (
    ("gen_ai.usage.prompt_tokens", "prompt_tokens"),
    ("gen_ai.usage.completion_tokens", "completion_tokens"),
    ("gen_ai.usage.cached_tokens", "cached_tokens"),
    ("gen_ai.latency.e2e", "e2e_latency_s"),
    ("gen_ai.latency.time_to_first_token", "ttft_s"),
    ("gen_ai.latency.time_in_model_decode", "decode_latency_s"),
    ("gen_ai.latency.time_in_model_prefill", "prefill_latency_s"),
    ("gen_ai.response.model", "model"),
)


def _module_name(trace_ctx):
    """Sync class exposes ``self.module_name``; the async class keeps it in
    ``self._init_args`` and has no direct attribute (v0.5.21)."""
    name = getattr(trace_ctx, "module_name", None)
    if name is None:
        init_args = getattr(trace_ctx, "_init_args", None)
        if isinstance(init_args, dict):
            name = init_args.get("module_name")
    return name


def _default_trace_ids(trace_ctx):
    """Return ``(trace_id_hex32, span_id_hex16)`` from the surviving root span
    context, falling back to the async W3C carrier. ``("", "")`` when neither
    yields a valid trace id."""
    ctx = getattr(trace_ctx, "root_span_context", None)
    if ctx is not None:
        try:
            from opentelemetry import trace as otel_trace

            sc = otel_trace.get_current_span(ctx).get_span_context()
            if sc.trace_id:
                return format(sc.trace_id, "032x"), format(sc.span_id, "016x")
        except Exception:  # noqa: BLE001 - fall back to carrier
            pass
    carrier = getattr(trace_ctx, "_root_span_carrier", None)
    if isinstance(carrier, dict):
        parts = carrier.get("traceparent", "").split("-")
        if len(parts) >= 3 and parts[1] and parts[2]:
            return parts[1], parts[2]
    return "", ""


def _default_emit(rec) -> None:
    """Bare JSONL on stdout (no logging prefix) so Alloy stage.json can parse it."""
    print(json.dumps(rec, ensure_ascii=False), flush=True)


def _finish_reason(attrs):
    """``gen_ai.response.finish_reasons`` is a JSON list string (e.g. ``["stop"]``);
    surface the first element, best-effort."""
    raw = attrs.get("gen_ai.response.finish_reasons")
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list) and parsed:
            return parsed[0]
    except Exception:  # noqa: BLE001
        pass
    return raw


def _make_hook(emit, trace_ids):
    """Build the AFTER hook; ``emit`` and ``trace_ids`` captured so the call path
    never imports sglang/opentelemetry at hook time and tests can supply fakes."""

    def request_end_hook(result, trace_ctx, ts=None, attrs=None):
        try:
            if not getattr(trace_ctx, "tracing_enable", False):
                return None
            if _module_name(trace_ctx) != "request":
                return None
            tid, sid = trace_ids(trace_ctx)
            if not tid:
                return None
            a = attrs if isinstance(attrs, dict) else {}
            rid = getattr(trace_ctx, "rid", None) or a.get("gen_ai.request.id") or ""
            rec = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "level": "INFO",
                "component": COMPONENT,
                "x_request_id": rid,
                "trace_id": tid,
                "span_id": sid,
                "msg": "request_end",
            }
            for key, field in _ATTR_FIELDS:
                if key in a:
                    rec[field] = a[key]
            reason = _finish_reason(a)
            if reason is not None:
                rec["finish_reason"] = reason
            emit(rec)
        except Exception:  # noqa: BLE001 - a broken emit must not kill the engine
            pass
        return None

    request_end_hook._ik_request_end_log = True  # type: ignore[attr-defined]
    return request_end_hook


def _already_registered(hook_registry) -> bool:
    entries = getattr(hook_registry, "_hooks", {}).get(TARGET, ())
    return any(getattr(hook, "_ik_request_end_log", False) for _, hook, _ in entries)


def apply(ctx: Context) -> ApplyResult:
    try:
        from sglang.srt.observability.trace import TraceReqContext
        from sglang.srt.plugins.hook_registry import HookRegistry, HookType
    except ImportError as exc:
        return ApplyResult(applied=False, note=f"sglang not importable ({exc})")

    if not callable(getattr(TraceReqContext, "trace_req_finish", None)):
        return ApplyResult(
            applied=False,
            note="sglang version lacks TraceReqContext.trace_req_finish",
        )
    if not callable(getattr(HookRegistry, "register", None)) or not hasattr(HookRegistry, "_hooks"):
        return ApplyResult(applied=False, note="sglang version lacks HookRegistry")

    if _already_registered(HookRegistry):
        return ApplyResult(applied=True, note=f"already applied (AFTER hook on {TARGET})")

    hook = _make_hook(_default_emit, _default_trace_ids)
    HookRegistry.register(TARGET, hook, HookType.AFTER)
    targets = [TARGET]

    # In async mode the root span is finished in the main process by
    # TraceReqContextAsync, so it needs its own hook; the exporter handles
    # req_finish via abort() and never fires a second time. Without the
    # trace_async module (older builds) this is a best-effort skip and the
    # sync path still applies.
    try:
        from sglang.srt.observability.trace_async import TraceReqContextAsync
    except ImportError:
        TraceReqContextAsync = None
    if TraceReqContextAsync is not None and callable(
        getattr(TraceReqContextAsync, "trace_req_finish", None)
    ):
        HookRegistry.register(ASYNC_TARGET, hook, HookType.AFTER)
        targets.append(ASYNC_TARGET)

    return ApplyResult(
        applied=True,
        note=(f"AFTER hook on {' + '.join(targets)} (request_end JSONL with trace_id bridge)"),
        warnings=[
            "emits only module_name='request' spans with a valid trace_id; "
            "mooncake/hicache/thread spans untouched",
            "fires once per request in the main process; the async exporter "
            "handles req_finish via abort(), not trace_req_finish",
            "emits only when tracing is enabled (TraceNullContext when off)",
        ],
    )
