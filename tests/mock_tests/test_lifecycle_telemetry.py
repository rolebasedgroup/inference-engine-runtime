"""Tests for lifecycle spans and metrics."""

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from patio.lifecycle.telemetry import LifecycleTelemetry
from patio.metrics.metrics import patio_registry


def _sample(name, labels):
    return patio_registry.get_sample_value(name, labels) or 0.0


@pytest.mark.asyncio
async def test_wrap_hook_success_emits_pass_and_child_spans():
    exporter = InMemorySpanExporter()
    telemetry = LifecycleTelemetry(span_exporter=exporter)
    before = _sample("patio_reconcile_pass_total", {"outcome": "success"})

    async def discovery_offboard() -> None:
        pass

    wrapped = telemetry.wrap_hook("patio.com/serving=off", discovery_offboard)
    assert wrapped.__name__ == "discovery_offboard"
    await wrapped()

    spans = exporter.get_finished_spans()
    assert [s.name for s in spans] == ["discovery_offboard", "patio.reconcile.pass"]
    child, root = spans
    assert child.attributes["patio.outcome"] == "success"
    assert child.attributes["patio.callback"] == "discovery_offboard"
    assert root.attributes["patio.signal"] == "patio.com/serving=off"
    assert root.attributes["patio.marker.key"] == "patio.com/serving"
    assert root.attributes["patio.marker.value"] == "off"
    assert root.attributes["patio.outcome"] == "success"
    assert child.parent.span_id == root.context.span_id
    assert child.context.trace_id == root.context.trace_id
    assert _sample("patio_reconcile_pass_total", {"outcome": "success"}) == before + 1
    assert (
        _sample(
            "patio_reconcile_callback_duration_seconds_count",
            {"callback": "discovery_offboard", "outcome": "success"},
        )
        >= 1
    )


@pytest.mark.asyncio
async def test_wrap_hook_failure_records_fail_and_reraises():
    exporter = InMemorySpanExporter()
    telemetry = LifecycleTelemetry(span_exporter=exporter)
    before = _sample("patio_reconcile_pass_total", {"outcome": "fail"})

    async def discovery_offboard() -> None:
        raise RuntimeError("patch failed")

    wrapped = telemetry.wrap_hook("patio.com/serving=off", discovery_offboard)
    with pytest.raises(RuntimeError, match="patch failed"):
        await wrapped()

    child, root = exporter.get_finished_spans()
    assert child.attributes["patio.outcome"] == "fail"
    assert child.status.status_code == StatusCode.ERROR
    assert root.attributes["patio.outcome"] == "fail"
    assert _sample("patio_reconcile_pass_total", {"outcome": "fail"}) == before + 1


@pytest.mark.asyncio
async def test_wrap_hook_span_is_independent_of_ambient_request_trace():
    exporter = InMemorySpanExporter()
    telemetry = LifecycleTelemetry(span_exporter=exporter)

    async def discovery_offboard() -> None:
        pass

    wrapped = telemetry.wrap_hook("patio.com/serving=off", discovery_offboard)
    with telemetry.tracer.start_as_current_span("ambient.request") as ambient:
        ambient_trace_id = ambient.get_span_context().trace_id
        await wrapped()
        # Ambient span is still open, so only the lifecycle spans are finished.
        child, root = exporter.get_finished_spans()
    assert root.name == "patio.reconcile.pass"
    assert root.parent is None
    assert root.context.trace_id != ambient_trace_id
    assert child.parent.span_id == root.context.span_id
    assert child.context.trace_id == root.context.trace_id


@pytest.mark.asyncio
async def test_refresh_gate_state_reads_pod_label_truth():
    telemetry = LifecycleTelemetry(span_exporter=InMemorySpanExporter())

    class FakeClient:
        def __init__(self, labels):
            self._labels = labels

        async def get_labels(self):
            return dict(self._labels)

    await telemetry.refresh_gate_state(FakeClient({"patio.com/serving": "true"}))
    assert _sample("patio_serving_gate_state", {}) == 1
    await telemetry.refresh_gate_state(FakeClient({}))
    assert _sample("patio_serving_gate_state", {}) == 0
    await telemetry.refresh_gate_state(FakeClient({"patio.com/serving": "false"}))
    assert _sample("patio_serving_gate_state", {}) == 0
