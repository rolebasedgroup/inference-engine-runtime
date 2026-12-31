"""Normalise request root spans: name ``{role} Req {rid8}`` -> ``chat {model}``.

SGLang v0.5.21 creates the request root span in
``TraceReqContext.trace_req_start`` with ``name=f"{role} Req {orig_rid[:8]}"``
(observability/trace.py). A rid inside the span name makes the span_name
cardinality of the collector's spanmetrics explode with traffic. This module
registers an AFTER hook on that method through SGLang's native HookRegistry,
renames the root span to the low-cardinality ``chat {model}`` (the rid stays
available as a span attribute) and adds the gen_ai semantic-convention
attributes ``gen_ai.operation.name=chat`` / ``gen_ai.provider.name=sglang`` /
``gen_ai.request.model={model}``.

Why this is safe:

* **Two choke points**: in sync mode the root span is created by
  ``TraceReqContext.trace_req_start`` (observability/trace.py); in **async
  mode** (``SGLANG_TRACE_ASYNC=1``) the root span is created by
  ``TraceReqContextAsync.trace_req_start`` (observability/trace_async.py) in
  the main/tokenizer process, while the exporter process only replays child
  spans with the sync class. Both classes must be hooked or the async root
  span keeps its ``{role} Req {rid8}`` name. A missing async class (older
  builds) is best-effort: only the sync class is hooked, never a raise.
* **Request spans only**: gate ``module_name == "request"`` — the sync class
  reads ``self.module_name``, the async class has no such attribute and reads
  ``self._init_args["module_name"]``. mooncake Sender (module_name="mooncake"),
  hicache and thread spans are untouched and are never normalised to chat.
* The hook body swallows every exception: a failed rename must never take the
  engine down. Returning None keeps the original result (AFTER rule).
* Version probe: a missing target method / HookRegistry reports not-applied
  with a reason instead of raising.
* Idempotent: a second apply finds its own marked hook.
* The model name is resolved lazily and cached: ``get_serving()
  .served_model_name`` (readable from tokenizer/scheduler), falling back to
  server_args; when it cannot be resolved the name is ``chat`` and
  ``request.model`` is not written.

Thread-span name suffix (same switch): SGLang's ``trace.py:__create_thread_context``
names Tokenizer/Scheduler child spans ``{label} [TP n] (host:{host_id[:8]} |
pid:{pid})``. The host hash changes with rescheduling and the pid with every
restart, so span_name cardinality keeps growing. An OTel
``SpanProcessor.on_start`` (a ``TracerProvider.__init__`` wrap, the same seam
as trace_sampler; the two wraps compose in either order) strips the
``\s*\(host:\S+ \| pid:\d+\)$`` suffix and keeps the bounded rank
segment; host_id/pid/thread_label/rank are already span attributes
(trace.py:404-410), so no information is lost. The regex is the gate: chat
root / mooncake / hicache names do not match and pass through unchanged. A
missing SDK or a mismatched API is a best-effort skip; the root rename hook
still applies.
"""

from __future__ import annotations

import functools
import importlib
import re

from inference_kit.registry import ApplyResult, Context

TARGET = "sglang.srt.observability.trace.TraceReqContext.trace_req_start"
ASYNC_TARGET = "sglang.srt.observability.trace_async.TraceReqContextAsync.trace_req_start"

OPERATION = "chat"
PROVIDER = "sglang"

_SDK_MODULE = "opentelemetry.sdk.trace"

#: SGLang's ``trace.py:__create_thread_context`` names Tokenizer/Scheduler
#: child spans ``{label} [TP n] (host:{host_id[:8]} | pid:{pid})``. The host
#: hash changes on rescheduling and the pid on every restart, so span_name
#: cardinality keeps growing. host_id/pid/thread_label/rank are already span
#: attributes (trace.py:404-410), so stripping the suffix loses nothing; the
#: bounded rank segment stays.
_HOST_PID_SUFFIX = re.compile(r"\s*\(host:\S+ \| pid:\d+\)$")

#: Served model name resolved in this process ("" = not resolved yet; retried
#: per request until it succeeds).
_MODEL_CACHE = ""


def _default_resolve_model() -> str:
    global _MODEL_CACHE
    if _MODEL_CACHE:
        return _MODEL_CACHE
    model = ""
    try:
        from sglang.srt.runtime_context import get_serving

        model = get_serving().served_model_name or ""
    except Exception:  # noqa: BLE001 - fall back on failure, never raise
        model = ""
    if not model:
        try:
            from sglang.srt.server_args import get_server_args

            sa = get_server_args()
            model = getattr(sa, "served_model_name", "") or ""
            if not model:
                path = getattr(sa, "model_path", "") or ""
                model = path.rstrip("/").rsplit("/", 1)[-1]
        except Exception:  # noqa: BLE001
            model = ""
    if model:
        _MODEL_CACHE = model
    return model


def _module_name(trace_ctx):
    """Sync class exposes ``self.module_name``; the async class keeps it in
    ``self._init_args`` and has no direct attribute (v0.5.21)."""
    name = getattr(trace_ctx, "module_name", None)
    if name is None:
        init_args = getattr(trace_ctx, "_init_args", None)
        if isinstance(init_args, dict):
            name = init_args.get("module_name")
    return name


def _make_hook(resolve_model):
    """Build the AFTER hook; ``resolve_model`` captured so the call path never
    imports sglang at hook time and tests can supply a fake."""

    def semconv_hook(result, trace_ctx, ts=None):
        try:
            if not getattr(trace_ctx, "tracing_enable", False):
                return None
            if _module_name(trace_ctx) != "request":
                return None
            span = getattr(trace_ctx, "root_span", None)
            if span is None:
                return None
            model = resolve_model()
            span.update_name(f"{OPERATION} {model}" if model else OPERATION)
            span.set_attribute("gen_ai.operation.name", OPERATION)
            span.set_attribute("gen_ai.provider.name", PROVIDER)
            if model:
                span.set_attribute("gen_ai.request.model", model)
        except Exception:  # noqa: BLE001 - a broken span must not kill the engine
            pass
        return None

    semconv_hook._ik_span_semconv = True  # type: ignore[attr-defined]
    return semconv_hook


def _already_registered(hook_registry) -> bool:
    entries = getattr(hook_registry, "_hooks", {}).get(TARGET, ())
    return any(getattr(hook, "_ik_span_semconv", False) for _, hook, _ in entries)


def _make_strip_processor(sdk):
    """SpanProcessor that strips the ``(host:… | pid:…)`` thread-span name
    suffix in on_start. Subclasses the SDK SpanProcessor when present; the regex
    is the gate, so non-thread spans (chat root / mooncake / hicache) pass through
    untouched. A broken span must never kill the engine."""
    base = getattr(sdk, "SpanProcessor", object)

    class _HostPidStripProcessor(base):
        def on_start(self, span, parent_context=None):
            try:
                name = span.name
                stripped = _HOST_PID_SUFFIX.sub("", name)
                if stripped != name:
                    span.update_name(stripped)
            except Exception:  # noqa: BLE001 - a broken span must not kill the engine
                pass

        def on_end(self, span):
            pass

        def shutdown(self):
            pass

        def force_flush(self, timeout_millis=None):
            return True

    return _HostPidStripProcessor()


def _register_strip_processor() -> str:
    """Best-effort: wrap ``TracerProvider.__init__`` to add the strip processor to
    every provider constructed in this process (same seam as trace_sampler; the
    two wraps compose in either order). Returns a note for the Feature Summary.
    SDK absent / API mismatch → skip with a reason, never raise: the root-rename
    hook still applies."""
    try:
        sdk = importlib.import_module(_SDK_MODULE)
    except ImportError as exc:
        return f"host|pid strip skipped: opentelemetry sdk unavailable ({exc})"

    provider_cls = getattr(sdk, "TracerProvider", None)
    if provider_cls is None or not callable(getattr(provider_cls, "add_span_processor", None)):
        return "host|pid strip skipped: TracerProvider.add_span_processor not found"

    if getattr(provider_cls.__init__, "_ik_span_semconv_strip", False):
        return "host|pid strip already applied (SpanProcessor.on_start)"

    processor = _make_strip_processor(sdk)
    original = provider_cls.__init__

    @functools.wraps(original)
    def stripped_init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        try:
            self.add_span_processor(processor)
        except Exception:  # noqa: BLE001 - registration must not break provider construction
            pass

    stripped_init._ik_span_semconv_strip = True
    provider_cls.__init__ = stripped_init
    return "host|pid thread-span name suffix stripped via SpanProcessor.on_start"


def apply(ctx: Context) -> ApplyResult:
    try:
        from sglang.srt.observability.trace import TraceReqContext
        from sglang.srt.plugins.hook_registry import HookRegistry, HookType
    except ImportError as exc:
        return ApplyResult(applied=False, note=f"sglang not importable ({exc})")

    if not callable(getattr(TraceReqContext, "trace_req_start", None)):
        return ApplyResult(
            applied=False,
            note="sglang version lacks TraceReqContext.trace_req_start",
        )
    if not callable(getattr(HookRegistry, "register", None)) or not hasattr(HookRegistry, "_hooks"):
        return ApplyResult(applied=False, note="sglang version lacks HookRegistry")

    if _already_registered(HookRegistry):
        return ApplyResult(applied=True, note=f"already applied (AFTER hook on {TARGET})")

    hook = _make_hook(_default_resolve_model)
    HookRegistry.register(TARGET, hook, HookType.AFTER)
    targets = [TARGET]

    # In async mode the root span is created in the main process by
    # TraceReqContextAsync, so it needs its own hook; without the
    # trace_async module (older builds) this is a best-effort skip and the
    # sync path still applies.
    try:
        from sglang.srt.observability.trace_async import TraceReqContextAsync
    except ImportError:
        TraceReqContextAsync = None
    if TraceReqContextAsync is not None and callable(
        getattr(TraceReqContextAsync, "trace_req_start", None)
    ):
        HookRegistry.register(ASYNC_TARGET, hook, HookType.AFTER)
        targets.append(ASYNC_TARGET)

    return ApplyResult(
        applied=True,
        note=(
            f"AFTER hook on {' + '.join(targets)} "
            "(request root span → chat {model} + gen_ai attrs)"
        ),
        warnings=[
            "renames only module_name='request' root spans; mooncake/hicache/"
            "thread spans untouched",
            "async root span is created in the main process by TraceReqContextAsync; "
            "both sync and async classes are hooked",
            _register_strip_processor(),
        ],
    )
