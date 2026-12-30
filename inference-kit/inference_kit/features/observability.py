"""Observability for SGLang — one feature, four signals, both halves.

The engine's observability surface splits into four independent signals. Each
is one ``IK_<SIGNAL>`` switch of this feature and combines an exec half (the
launch flags that turn the signal on) with an in-process half (the hooks that
make the signal useful):

===============  ================================  ===========================================
``IK_TRACE``    ``--enable-trace`` + OTLP endpoint  request span normalisation, trace id
                                                     ratio sampler, header gating, TTFT
                                                     event, request_end JSONL, request id
``IK_FPM``      ``--enable-forward-pass-metrics``  publisher gated to attention-CP rank 0,
                                                     guard for batches without ``seq_lens_cpu``
``IK_KV_EVENTS`` ``--kv-events-config``            —
``IK_METRICS``  ``--enable-metrics``               —
===============  ================================  ===========================================

When the feature is enabled and a signal switch is unset, only ``IK_METRICS``
defaults to on; trace, FPM and KV events default to off — they change what the
engine emits and need a collector or a sidecar to be useful.

A signal whose enable flag the user already wrote keeps the authored flag (the
exec half skips it with a reason) while its in-process half still applies.

The feature declares no feature-level ``requires``: that gate would skip the
whole feature when one signal's package is missing. Each signal's packages are
probed inside :func:`plan` instead, and only the signal that cannot work is
skipped, with the ``pip install`` command in the Summary.

FastAPI native telemetry (HTTP-layer spans, 0.142+) is controlled by
``IK_FASTAPI_TELEMETRY`` when trace is on: ``off`` (default) disables it for
every request — the engine's own span tree is the request trace — and
``header`` keeps it only for requests carrying a ``traceparent`` header.
The already-built engine app (sglang constructs ``http_server.app`` before
plugins load) is patched in place, so both modes mean the same on engines
that construct it with telemetry disabled (sglang >= 0.5.22) and on older
ones.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping

from inference_kit import deps
from inference_kit.engines import SGLANG
from inference_kit.features._observability import (
    fastapi_disable,
    fastapi_require_header,
    first_token,
    fpm_cp_gate,
    fpm_seq_lens_guard,
    request_end_log,
    request_id,
    signals,
    span_semconv,
    trace_require_header,
    trace_sampler,
)
from inference_kit.registry import (
    ApplyResult,
    Context,
    Injection,
    SkipFeature,
    register,
)

NAME = "observability"

SIGNALS = ("trace", "fpm", "kv_events", "metrics")

SIGNAL_VARS = {
    "trace": "IK_TRACE",
    "fpm": "IK_FPM",
    "kv_events": "IK_KV_EVENTS",
    "metrics": "IK_METRICS",
}

#: Whether a signal is on when its switch is unset.
SIGNAL_DEFAULTS = {"trace": False, "fpm": False, "kv_events": False, "metrics": True}

FASTAPI_TELEMETRY_VAR = "IK_FASTAPI_TELEMETRY"
SAMPLER_VAR = "IK_TRACE_SAMPLER_ARG"
KEEP_INTERNAL_VAR = "IK_TRACE_REQUIRE_HEADER_KEEP_INTERNAL"

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"0", "false", "no", "off"})

_PLANS = {
    "trace": signals.trace_plan,
    "fpm": signals.fpm_plan,
    "kv_events": signals.kv_events_plan,
    "metrics": signals.metrics_plan,
}

#: In-process halves per signal, in application order.
_APPLIERS = {
    "trace": (
        span_semconv.apply,
        trace_sampler.apply,
        trace_require_header.apply,
        first_token.apply,
        request_id.apply,
        request_end_log.apply,
    ),
    "fpm": (fpm_cp_gate.apply, fpm_seq_lens_guard.apply),
}


def signal_on(env: Mapping[str, str], signal: str) -> bool:
    """The ``IK_<SIGNAL>`` switch, falling back to the signal's default.

    An unset or unparseable value means the default, the same way an
    unparseable ``IK_<NAME>`` falls through to the level axis."""
    raw = env.get(SIGNAL_VARS[signal])
    if raw is None:
        return SIGNAL_DEFAULTS[signal]
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    return SIGNAL_DEFAULTS[signal]


def enabled_signals(env: Mapping[str, str]) -> tuple[str, ...]:
    return tuple(signal for signal in SIGNALS if signal_on(env, signal))


def fastapi_telemetry(env: Mapping[str, str]) -> str:
    """``off`` (default), ``header``, or ``""`` for a value that names neither."""
    mode = env.get(FASTAPI_TELEMETRY_VAR, "").strip().lower() or "off"
    return mode if mode in ("off", "header") else ""


def plan(ctx: Context) -> Injection:
    on = enabled_signals(ctx.env)
    if not on:
        raise SkipFeature(
            "all signals are off (IK_TRACE, IK_FPM, IK_KV_EVENTS, IK_METRICS); nothing to inject"
        )

    env: dict[str, str] = {}
    argv: list[str] = []
    notes: list[str] = []
    skipped: list[str] = []
    warnings: list[str] = []
    for signal in on:
        absent = deps.missing(signals.SIGNAL_REQUIRES[signal])
        if absent:
            reason = deps.describe(absent)
            warnings.append(f"{signal} signal skipped — {reason}")
            skipped.append(signal)
            continue
        try:
            injection = _PLANS[signal](ctx)
        except SkipFeature as exc:
            warnings.append(f"{signal} signal skipped — {exc}")
            skipped.append(signal)
            continue
        env.update(injection.env)
        argv.extend(injection.argv)
        notes.append(f"{signal}: {injection.note}")
        warnings.extend(f"{signal}: {w}" for w in injection.warnings)

    note = "; ".join(notes) if notes else "no launch flag to inject"
    if skipped:
        note += "; not injected: " + ", ".join(skipped)
    return Injection(env=env, argv=tuple(argv), note=note, warnings=tuple(warnings))


def _run_applier(applier: Callable[[Context], ApplyResult], ctx: Context) -> ApplyResult:
    """One hook crashing must not stop the other hooks of the enabled signals."""
    try:
        return applier(ctx)
    except Exception as exc:  # noqa: BLE001 - the engine must survive us
        return ApplyResult(applied=False, note=f"apply() raised {type(exc).__name__}: {exc}")


def apply(ctx: Context) -> ApplyResult:
    on = enabled_signals(ctx.env)
    results: list[tuple[str, ApplyResult]] = []
    for signal in on:
        for applier in _APPLIERS.get(signal, ()):
            label = applier.__module__.rsplit(".", 1)[-1]
            results.append((label, _run_applier(applier, ctx)))
        if signal == "trace":
            mode = fastapi_telemetry(ctx.env)
            if not mode:
                results.append(
                    (
                        "fastapi_telemetry",
                        ApplyResult(
                            applied=False,
                            note=f"{FASTAPI_TELEMETRY_VAR}={ctx.env.get(FASTAPI_TELEMETRY_VAR)!r}"
                            " names neither 'off' nor 'header'",
                        ),
                    )
                )
            else:
                applier = fastapi_disable.apply if mode == "off" else fastapi_require_header.apply
                results.append((f"fastapi_{mode}", applier(ctx)))

    applied = [(label, result) for label, result in results if result.applied]
    warnings = [f"{label}: {w}" for label, result in applied for w in result.warnings]
    not_applied = [f"{label}: {result.note}" for label, result in results if not result.applied]
    if not applied:
        return ApplyResult(
            applied=False,
            note="; ".join(not_applied)
            if not_applied
            else "no in-process half for the enabled signals",
        )
    note = "; ".join(f"{label} — {result.note}" for label, result in applied)
    if not_applied:
        warnings.extend(f"{line} — not applied" for line in not_applied)
    return ApplyResult(applied=True, note=note, warnings=tuple(warnings))


FEATURE = register(
    NAME,
    level=2,  # changes what the engine emits and how requests are traced
    engines=(SGLANG,),
    plan=plan,
    apply=apply,
    cost="runtime",  # guarded per-request hooks on the trace and FPM paths
    params={
        "trace": SIGNAL_VARS["trace"],
        "fpm": SIGNAL_VARS["fpm"],
        "kv-events": SIGNAL_VARS["kv_events"],
        "metrics": SIGNAL_VARS["metrics"],
        "otlp-endpoint": signals.ENDPOINT_VAR,
        "trace-level": signals.TRACE_LEVEL_VAR,
        "trace-async": signals.TRACE_ASYNC_VAR,
        "sampler-ratio": SAMPLER_VAR,
        "keep-internal": KEEP_INTERNAL_VAR,
        "fastapi-telemetry": FASTAPI_TELEMETRY_VAR,
        "fpm-ipc-name": signals.FPM_IPC_VAR,
        "kv-events-config": signals.KV_CONFIG_VAR,
    },
)
