"""Produce trace spans only for requests that carry a ``traceparent`` header.

This is the engine-side half of gateway header sampling.

Why a patch rather than configuration: SGLang's ``TraceReqContext`` decides
whether to trace from ``opentelemetry_initialized and trace_level > 0`` only
(observability/trace.py) — there is no header condition and no native
sampling-ratio flag. With ``--enable-trace`` every request produces spans;
requests without ``traceparent`` get a 64-bit trace id from
``TraceCustomIdGenerator`` and show up in the backend as single-role orphan
traces. The gateway sampling contract is: the gateway injects a
``traceparent`` with flags=01/00 according to its sampling decision, and the
engine stays silent for unmarked requests.

Mechanism: wrap ``TraceReqContext.__init__`` and
``TraceReqContextAsync.__init__``; a construction without a ``traceparent``
header takes the native tracing-disabled path directly (only ``rid``,
``trace_level`` and ``tracing_enable=False`` are set). The short-circuit must
happen *before* the original constructor: the async enabled path buffers an
"init" op to the exporter process, and setting tracing_enable to False
afterwards leaves that op in flight.

Requests with the header are unaffected: flags=00/01 stay with the SDK
sampler (ParentBased honours remote flags). Known side effect: headerless
engine-internal contexts (mooncake KV sender, hicache) are gated the same way
— they never carry traceparent — and their spans are dropped too.

``IK_TRACE_REQUIRE_HEADER_KEEP_INTERNAL=1`` keeps native tracing for internal
contexts: constructions with a non-empty ``module_name`` other than "request"
(mooncake/hicache and other engine-internal modules) are not gated; the
request path (module_name="request" or absent) is gated as before. The cost:
internal spans are emitted for unsampled/headerless requests too and appear
as orphan traces in the backend — KV-transfer observability versus strict
silence is the deployer's choice. The request path is identified by
``req_time_stats.init_trace_ctx``, which always passes module_name="request"
(v0.5.21).
"""

from __future__ import annotations

import functools
import importlib
import inspect
from collections.abc import Mapping

from inference_kit.registry import ApplyResult, Context

KEEP_INTERNAL = "IK_TRACE_REQUIRE_HEADER_KEEP_INTERNAL"

_TRACE_MODULE = "sglang.srt.observability.trace"
_ASYNC_MODULE = "sglang.srt.observability.trace_async"


def _has_traceparent(header: Mapping[str, str] | None) -> bool:
    if not header:
        return False
    return any(key.lower() == "traceparent" for key in header)


def _probe_class(cls: type) -> tuple[int, int | None, int | None] | str:
    """Locate the header (and optional trace_level / module_name) parameters.

    Returns 0-based positions inside ``*args`` (without self); when the
    constructor signature is not what this module expects, the reason string
    is returned instead — a future SGLang refactor must show up as NOT
    applied, never as a wrong patch.
    """
    params = list(inspect.signature(cls.__init__).parameters)
    if "external_trace_header" not in params:
        return f"{cls.__name__}.__init__ has no external_trace_header parameter"
    header_pos = params.index("external_trace_header") - 1
    level_pos = params.index("trace_level") - 1 if "trace_level" in params else None
    module_pos = params.index("module_name") - 1 if "module_name" in params else None
    return header_pos, level_pos, module_pos


def _install(
    cls: type,
    trace_mod,
    header_pos: int,
    level_pos: int | None,
    module_pos: int | None,
    keep_internal: bool,
) -> None:
    original = cls.__init__

    @functools.wraps(original)
    def gated_init(self, *args, **kwargs):
        header = kwargs.get("external_trace_header")
        if header is None and len(args) > header_pos:
            header = args[header_pos]
        if _has_traceparent(header):
            return original(self, *args, **kwargs)
        if keep_internal:
            module = kwargs.get("module_name")
            if module is None and module_pos is not None and len(args) > module_pos:
                module = args[module_pos]
            if module and module != "request":
                return original(self, *args, **kwargs)
        # Shaped exactly like the native disabled path: the caller swaps in
        # TraceNullContext after checking tracing_enable and must not expect
        # any attribute beyond these three.
        self.rid = str(args[0] if args else kwargs["rid"])
        level = kwargs.get("trace_level")
        if level is None and level_pos is not None and len(args) > level_pos:
            level = args[level_pos]
        self.trace_level = level if level is not None else trace_mod.get_global_trace_level()
        self.tracing_enable = False

    gated_init._ik_trace_require_header = True
    cls.__init__ = gated_init


def apply(ctx: Context) -> ApplyResult:
    keep_internal = ctx.env.get(KEEP_INTERNAL, "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    try:
        trace_mod = importlib.import_module(_TRACE_MODULE)
    except ImportError as exc:
        return ApplyResult(applied=False, note=f"sglang trace module unavailable ({exc})")

    sync_cls = getattr(trace_mod, "TraceReqContext", None)
    if sync_cls is None:
        return ApplyResult(applied=False, note=f"{_TRACE_MODULE}.TraceReqContext not found")

    try:
        async_mod = importlib.import_module(_ASYNC_MODULE)
        async_cls = getattr(async_mod, "TraceReqContextAsync", None)
    except ImportError:
        async_cls = None

    # Probe every target before patching any: an engine gated on only one
    # path still emits headerless spans through the other.
    targets = [(sync_cls, "TraceReqContext")]
    if async_cls is not None:
        targets.append((async_cls, "TraceReqContextAsync"))
    probed = []
    for cls, label in targets:
        positions = _probe_class(cls)
        if isinstance(positions, str):
            return ApplyResult(applied=False, note=positions)
        header_pos, level_pos, module_pos = positions
        if keep_internal and module_pos is None:
            return ApplyResult(
                applied=False,
                note=(
                    f"{cls.__name__}.__init__ has no module_name parameter "
                    f"(required by {KEEP_INTERNAL})"
                ),
            )
        probed.append((cls, header_pos, level_pos, module_pos))

    warnings = []
    if async_cls is None:
        warnings.append(
            "TraceReqContextAsync not present in this sglang build; only the sync context is gated"
        )

    pending = [
        (cls, header_pos, level_pos, module_pos)
        for cls, header_pos, level_pos, module_pos in probed
        if not getattr(cls.__init__, "_ik_trace_require_header", False)
    ]
    if not pending:
        return ApplyResult(
            applied=True,
            note="already applied (trace spans require a traceparent header)",
            warnings=warnings,
        )

    for cls, header_pos, level_pos, module_pos in pending:
        _install(cls, trace_mod, header_pos, level_pos, module_pos, keep_internal)

    gated = ", ".join(cls.__name__ for cls, _, _, _ in probed)
    if keep_internal:
        warnings.append(
            "internal-module spans (mooncake KV sender, hicache) are emitted "
            "even for unsampled/headerless requests — they appear as orphan traces"
        )
        return ApplyResult(
            applied=True,
            note=(
                f"trace spans require a traceparent header ({gated} gated; "
                "internal modules keep native tracing)"
            ),
            warnings=warnings,
        )

    warnings.append(
        "headerless engine-internal contexts (mooncake KV sender, hicache) "
        "are gated too — their spans are dropped"
    )
    return ApplyResult(
        applied=True,
        note=f"trace spans require a traceparent header ({gated} gated)",
        warnings=warnings,
    )
