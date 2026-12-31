"""Launch flags for the four observability signals — the exec half's building blocks.

SGLang's observability surface is four independent flag groups (trace, forward
pass metrics, KV block events, Prometheus metrics). Each is one signal of the
``observability`` feature with its own ``IK_<SIGNAL>`` switch, so a deployment
can turn any signal on or off without touching the others.

Two properties make the migration from authored args safe:

* A signal whose enable flag the user already wrote is skipped with a reason —
  authored args and injected args can coexist during rollout or rollback
  without double injection.
* ``$(RBG_ROLE_INSTANCE_NAME)`` in authored args is expanded by kubelet;
  CLI-injected argv gets no such expansion, so the FPM worker id is resolved
  here from the controller-injected env (hostname fallback, with a warning).

Each signal also declares the packages its flag makes sglang import
(``SIGNAL_REQUIRES``). They are probed in the engine's environment before
injection: an image built without them would otherwise start, hit the import,
and die with ``--enable-trace`` raising "opentelemetry package is not
installed".
"""

from __future__ import annotations

import json
import socket

from inference_kit.registry import ConfigError, Context, Injection, SkipFeature

ENDPOINT_VAR = "IK_TRACE_OTLP_ENDPOINT"
#: Fallback when IK_TRACE_OTLP_ENDPOINT is unset: the standard OTel exporter
#: variable, which a deployment typically sets for every container already.
OTEL_ENDPOINT_VAR = "OTEL_EXPORTER_OTLP_ENDPOINT"
TRACE_LEVEL_VAR = "IK_TRACE_LEVEL"
TRACE_ASYNC_VAR = "IK_TRACE_ASYNC"
FPM_IPC_VAR = "IK_FPM_IPC_NAME"
KV_CONFIG_VAR = "IK_KV_EVENTS_CONFIG"

#: Packages probed per signal before its flag is injected (import name -> pip
#: install spec). Trace: what ``sglang.srt.observability.trace`` imports behind
#: a single try/except (sglang 0.5.13 through main) — any one of them missing
#: disables tracing and makes ``--enable-trace`` raise; all four come from
#: sglang's ``tracing`` extra.
SIGNAL_REQUIRES = {
    "trace": {
        "opentelemetry": "sglang[tracing]",
        "opentelemetry.sdk.trace": "sglang[tracing]",
        "opentelemetry.exporter.otlp.proto.grpc.trace_exporter": "sglang[tracing]",
        "opentelemetry.exporter.otlp.proto.http.trace_exporter": "sglang[tracing]",
    },
    "fpm": {"zmq": "pyzmq"},
    "kv_events": {"zmq": "pyzmq"},
    "metrics": {"prometheus_client": "prometheus-client"},
}

#: Matches the Patio sidecar's FPM_IPC_BASE default; the socket file is
#: <ipc-name>.<dp_rank>, shared through the sglang-fpm emptyDir volume.
DEFAULT_FPM_IPC = "ipc:///var/run/sglang-fpm/fpm"

DEFAULT_KV_CONFIG = '{"publisher":"zmq","endpoint":"tcp://*:5557"}'
DEFAULT_TRACE_LEVEL = "2"

#: Controller-injected pod identity.
RBG_INSTANCE_VAR = "RBG_ROLE_INSTANCE_NAME"


def trace_plan(ctx: Context) -> Injection:
    if ctx.argv_has_flag("--enable-trace"):
        raise SkipFeature("--enable-trace given by user; not overriding it")

    endpoint = (ctx.env.get(ENDPOINT_VAR, "") or ctx.env.get(OTEL_ENDPOINT_VAR, "")).strip()
    if not endpoint:
        raise SkipFeature(f"no collector address; set {ENDPOINT_VAR} or {OTEL_ENDPOINT_VAR}")

    level = ctx.env.get(TRACE_LEVEL_VAR, "").strip() or DEFAULT_TRACE_LEVEL
    env = {
        "SGLANG_TRACE_LEVEL": level,
        # /health and /health_generate otherwise generate a real token per
        # probe, polluting traces/RED/FPM with HEALTH_CHECK_* noise.
        "SGLANG_DIAG_BYPASS_HEALTH_GENERATE": "true",
    }
    # The async exporter keeps span export off the request path; the
    # in-process half hooks both the sync and the async context classes.
    if ctx.env.get(TRACE_ASYNC_VAR, "1").strip().lower() not in ("0", "false", "no", "off"):
        env["SGLANG_TRACE_ASYNC"] = "1"
    return Injection(
        env=env,
        argv=("--enable-trace", "--otlp-traces-endpoint", endpoint),
        note=f"endpoint={endpoint} level={level}",
    )


def fpm_plan(ctx: Context) -> Injection:
    if ctx.argv_has_flag("--enable-forward-pass-metrics"):
        raise SkipFeature("--enable-forward-pass-metrics given by user; not overriding it")

    ipc = ctx.env.get(FPM_IPC_VAR, "").strip() or DEFAULT_FPM_IPC
    worker_id = ctx.env.get(RBG_INSTANCE_VAR, "").strip()
    warnings: tuple[str, ...] = ()
    if not worker_id:
        worker_id = socket.gethostname()
        warnings = (f"{RBG_INSTANCE_VAR} unset; using hostname {worker_id!r} as worker id",)
    return Injection(
        argv=(
            "--enable-forward-pass-metrics",
            "--forward-pass-metrics-ipc-name",
            ipc,
            "--forward-pass-metrics-worker-id",
            worker_id,
        ),
        note=f"ipc={ipc} worker_id={worker_id}",
        warnings=warnings,
    )


def kv_events_plan(ctx: Context) -> Injection:
    if ctx.argv_has_flag("--kv-events-config"):
        raise SkipFeature("--kv-events-config given by user; not overriding it")

    config = ctx.env.get(KV_CONFIG_VAR, "").strip() or DEFAULT_KV_CONFIG
    try:
        parsed = json.loads(config)
    except ValueError as exc:
        raise ConfigError(f"{KV_CONFIG_VAR} is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ConfigError(f"{KV_CONFIG_VAR} must be a JSON object, got {config!r}")
    return Injection(
        argv=("--kv-events-config", config),
        note=f"config={config}",
    )


def metrics_plan(ctx: Context) -> Injection:
    if ctx.argv_has_flag("--enable-metrics"):
        raise SkipFeature("--enable-metrics given by user; not overriding it")
    return Injection(argv=("--enable-metrics",), note="prometheus /metrics enabled")
