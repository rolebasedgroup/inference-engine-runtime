"""Sample root spans by ``TraceIdRatioBased``; remote flags take precedence.

Why a patch rather than env: SGLang's ``process_tracing_init`` constructs
``TracerProvider(resource=..., id_generator=...)`` without a sampler, and the
OTel Python SDK does not read ``OTEL_TRACES_SAMPLER*`` either — the default
is ParentBased(ALWAYS_ON), which samples every root span without a parent.
The sampling ratio is therefore injected here.

Mechanism: wrap ``opentelemetry.sdk.trace.TracerProvider.__init__`` and inject
``ParentBased(root=TraceIdRatioBased(arg))`` into constructions that do not
pass a sampler explicitly. Every provider in the process gets the same
treatment: both SGLang's and FastAPI's native telemetry build their provider
without a sampler and are covered; a caller that passes one is respected.

Semantics: remote parent flags=01 -> sampled (ParentBased honours the parent
decision, so requests the gateway marked stay sampled); flags=00 -> dropped;
no parent -> by ratio. Complements trace_require_header: headerless requests
are already gated, and the ratio only applies to the remaining roots (e.g.
internal mooncake/hicache spans let through by keep-internal).

``IK_TRACE_SAMPLER_ARG``: the ratio in [0, 1], default 0.1; an invalid value
leaves the feature not applied.
"""

from __future__ import annotations

import functools
import importlib
import inspect

from inference_kit.registry import ApplyResult, Context

ARG = "IK_TRACE_SAMPLER_ARG"
DEFAULT_RATIO = 0.1

_SDK_MODULE = "opentelemetry.sdk.trace"
_SAMPLING_MODULE = "opentelemetry.sdk.trace.sampling"


def _parse_ratio(raw: str | None) -> float | str:
    if raw is None or raw.strip() == "":
        return DEFAULT_RATIO
    try:
        value = float(raw)
    except ValueError:
        return f"{ARG}={raw!r} is not a number"
    if not 0.0 <= value <= 1.0:
        return f"{ARG}={raw!r} outside [0, 1]"
    return value


def apply(ctx: Context) -> ApplyResult:
    ratio = _parse_ratio(ctx.env.get(ARG))
    if isinstance(ratio, str):
        return ApplyResult(applied=False, note=ratio)

    try:
        sdk = importlib.import_module(_SDK_MODULE)
        sampling = importlib.import_module(_SAMPLING_MODULE)
    except ImportError as exc:
        return ApplyResult(applied=False, note=f"opentelemetry sdk unavailable ({exc})")

    provider_cls = getattr(sdk, "TracerProvider", None)
    if provider_cls is None:
        return ApplyResult(applied=False, note=f"{_SDK_MODULE}.TracerProvider not found")

    params = list(inspect.signature(provider_cls.__init__).parameters)
    if "sampler" not in params:
        return ApplyResult(
            applied=False,
            note="TracerProvider.__init__ has no sampler parameter",
        )
    sampler_pos = params.index("sampler") - 1

    if getattr(provider_cls.__init__, "_ik_trace_sampler", False):
        return ApplyResult(
            applied=True,
            note="already applied (root spans sampled by trace id ratio)",
        )

    sampler = sampling.ParentBased(root=sampling.TraceIdRatioBased(ratio))
    original = provider_cls.__init__

    @functools.wraps(original)
    def sampled_init(self, *args, **kwargs):
        explicit = len(args) > sampler_pos or kwargs.get("sampler") is not None
        if not explicit:
            kwargs["sampler"] = sampler
        return original(self, *args, **kwargs)

    sampled_init._ik_trace_sampler = True
    provider_cls.__init__ = sampled_init

    return ApplyResult(
        applied=True,
        note=(
            f"root spans sampled at ratio {ratio} (ParentBased; remote traceparent flags respected)"
        ),
        warnings=[
            "applies to every TracerProvider constructed in this process "
            "without an explicit sampler (process-wide)"
        ],
    )
