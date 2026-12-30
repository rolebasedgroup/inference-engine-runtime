"""Lifecycle spans and Prometheus metrics for the event executor."""

from __future__ import annotations

import functools
import os
import time
from collections.abc import Awaitable, Callable

from opentelemetry.context import Context
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
from opentelemetry.trace import StatusCode
from prometheus_client import Counter, Gauge, Histogram

from patio.metrics.metrics import patio_registry

EventCallback = Callable[[], Awaitable[None]]

RECONCILE_PASS_TOTAL = Counter(
    "patio_reconcile_pass_total",
    "Hook passes executed by the lifecycle executor",
    ["outcome"],
    registry=patio_registry,
)
RECONCILE_CALLBACK_DURATION = Histogram(
    "patio_reconcile_callback_duration_seconds",
    "Lifecycle callback duration including pod patch and gate refresh",
    ["callback", "outcome"],
    registry=patio_registry,
)
SERVING_GATE_STATE = Gauge(
    "patio_serving_gate_state",
    "Whether this instance carries the serving label (1) or not (0)",
    registry=patio_registry,
)

SERVING_LABEL_KEY = "patio.com/serving"


class LifecycleTelemetry:
    """Tracer + hook wrapper for lifecycle telemetry.

    Spans are independent traces (never nested into request traces) and are
    only produced for hook passes that actually execute a callback. Start
    callbacks are intentionally not wrapped (startup telemetry is out of
    scope per the design). Resource attributes come from the standard
    OTEL_SERVICE_NAME / OTEL_RESOURCE_ATTRIBUTES environment variables.
    """

    def __init__(self, span_exporter=None):
        provider = TracerProvider(resource=Resource.create({}))
        if span_exporter is not None:
            provider.add_span_processor(SimpleSpanProcessor(span_exporter))
        elif os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
                OTLPSpanExporter,
            )

            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        self.tracer = provider.get_tracer("patio.lifecycle")

    def wrap_hook(self, signal: str, callback: EventCallback) -> EventCallback:
        name = getattr(callback, "__name__", "callback")
        key, _, value = signal.partition("=")

        @functools.wraps(callback)
        async def wrapped() -> None:
            with self.tracer.start_as_current_span(
                "patio.reconcile.pass",
                context=Context(),
                attributes={
                    "patio.signal": signal,
                    "patio.marker.key": key,
                    "patio.marker.value": value,
                },
            ) as root:
                with self.tracer.start_as_current_span(name, attributes={"patio.callback": name}) as child:
                    started = time.perf_counter()
                    try:
                        await callback()
                    except Exception:
                        duration = time.perf_counter() - started
                        child.set_attribute("patio.outcome", "fail")
                        child.set_status(StatusCode.ERROR)
                        root.set_attribute("patio.outcome", "fail")
                        RECONCILE_PASS_TOTAL.labels(outcome="fail").inc()
                        RECONCILE_CALLBACK_DURATION.labels(callback=name, outcome="fail").observe(duration)
                        raise
                    duration = time.perf_counter() - started
                    child.set_attribute("patio.outcome", "success")
                    root.set_attribute("patio.outcome", "success")
                    RECONCILE_PASS_TOTAL.labels(outcome="success").inc()
                    RECONCILE_CALLBACK_DURATION.labels(callback=name, outcome="success").observe(duration)

        return wrapped

    async def refresh_gate_state(self, pod_client) -> None:
        labels = await pod_client.get_labels()
        SERVING_GATE_STATE.set(1 if labels.get(SERVING_LABEL_KEY) == "true" else 0)
