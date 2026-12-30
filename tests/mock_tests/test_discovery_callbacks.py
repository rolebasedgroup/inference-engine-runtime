"""Tests for discovery serving-gate callbacks."""

import asyncio
from pathlib import Path

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from patio.application import PatioApplication
from patio.events.executor import MemorySignalSource
from patio.events.plugins.discovery import register_discovery_callbacks
from patio.events.registry import callback_plugins, reset_callback_registry
from patio.lifecycle.telemetry import SERVING_LABEL_KEY, LifecycleTelemetry
from patio.metrics.metrics import patio_registry


@pytest.fixture(autouse=True)
def clear_callback_registry():
    reset_callback_registry()
    yield
    reset_callback_registry()


class FakePodLabelClient:
    def __init__(self, labels=None):
        self.labels = dict(labels if labels is not None else {SERVING_LABEL_KEY: "true"})
        self.patches = []

    async def get_labels(self):
        return dict(self.labels)

    async def patch_labels(self, patch):
        self.patches.append(dict(patch))
        for key, value in patch.items():
            if value is None:
                self.labels.pop(key, None)
            else:
                self.labels[key] = value


def _register(client):
    telemetry = LifecycleTelemetry(span_exporter=InMemorySpanExporter())
    register_discovery_callbacks(client, telemetry)
    return telemetry


@pytest.mark.asyncio
async def test_offboard_removes_label_and_sets_gate_zero():
    client = FakePodLabelClient()
    _register(client)
    await callback_plugins["discovery_offboard"]()
    assert client.patches == [{SERVING_LABEL_KEY: None}]
    assert SERVING_LABEL_KEY not in client.labels
    assert patio_registry.get_sample_value("patio_serving_gate_state", {}) == 0


@pytest.mark.asyncio
async def test_onboard_restores_label_and_sets_gate_one():
    client = FakePodLabelClient(labels={})
    _register(client)
    await callback_plugins["discovery_onboard"]()
    assert client.patches == [{SERVING_LABEL_KEY: "true"}]
    assert patio_registry.get_sample_value("patio_serving_gate_state", {}) == 1


@pytest.mark.asyncio
async def test_offboard_idempotent_when_label_absent():
    client = FakePodLabelClient(labels={})
    _register(client)
    await callback_plugins["discovery_offboard"]()
    await callback_plugins["discovery_offboard"]()
    assert client.patches == [{SERVING_LABEL_KEY: None}, {SERVING_LABEL_KEY: None}]
    assert patio_registry.get_sample_value("patio_serving_gate_state", {}) == 0


@pytest.mark.asyncio
async def test_onboard_idempotent_when_label_present():
    client = FakePodLabelClient()
    _register(client)
    await callback_plugins["discovery_onboard"]()
    assert client.labels[SERVING_LABEL_KEY] == "true"
    assert patio_registry.get_sample_value("patio_serving_gate_state", {}) == 1


@pytest.mark.asyncio
async def test_patch_failure_propagates_for_executor_retry():
    class BrokenClient(FakePodLabelClient):
        async def patch_labels(self, patch):
            raise RuntimeError("api down")

    _register(BrokenClient())
    with pytest.raises(RuntimeError, match="api down"):
        await callback_plugins["discovery_offboard"]()


@pytest.mark.asyncio
async def test_signal_value_change_skips_clear():
    from patio.events.executor import EventExecutor, MemorySignalSource

    source = MemorySignalSource({"patio.com/serving=off"})

    async def cb():
        # 模拟控制器在回调执行期间把 off 改成了 on
        await source.clear("patio.com/serving=off")
        await source.add("patio.com/serving=on")

    executor = EventExecutor(
        start_callbacks=(),
        end_callbacks=(),
        hook_bindings=(("patio.com/serving=off", cb),),
        signal_source=source,
    )
    assert await executor.run_once() == 1
    assert await source.signals() == {"patio.com/serving=on"}


def _write_events(tmp_path: Path) -> Path:
    path = tmp_path / "events.yaml"
    path.write_text(
        """
event_callbacks:
  start:
    - engine_wait_ready
  hook:
    - signal: "patio.com/serving=off"
      callback: discovery_offboard
    - signal: "patio.com/serving=on"
      callback: discovery_onboard
""",
        encoding="utf-8",
    )
    return path


def _app(monkeypatch, tmp_path, client, source, exporter, events_path=None):
    class FakeRouterAdapter:
        async def add(self):
            return True

        async def remove(self):
            return True

    class FakeEngineProbe:
        async def ready(self):
            return True

    monkeypatch.setattr(
        "patio.application.create_router_adapter",
        lambda topo_type, worker_info: FakeRouterAdapter(),
    )
    monkeypatch.setattr(
        "patio.application.create_engine_probe",
        lambda topo_type, worker_info: FakeEngineProbe(),
    )
    return PatioApplication(
        worker_info={"port": 30000},
        topo_type="sglang",
        events_config=events_path or _write_events(tmp_path),
        signal_source=source,
        pod_label_client=client,
        telemetry=LifecycleTelemetry(span_exporter=exporter),
        poll_interval=0.01,
        heartbeat_interval=0.01,
    )


async def _wait_cleared(source, signal):
    for _ in range(200):
        await asyncio.sleep(0.01)
        if signal not in await source.signals():
            return
    raise AssertionError(f"signal not cleared: {signal}")


@pytest.mark.asyncio
async def test_application_offboard_onboard_full_cycle(monkeypatch, tmp_path):
    client = FakePodLabelClient()
    source = MemorySignalSource()
    exporter = InMemorySpanExporter()
    app = _app(monkeypatch, tmp_path, client, source, exporter)

    await app.start()
    # 启动后 gate 初始化 = 1，且 start 回调不产 span
    assert patio_registry.get_sample_value("patio_serving_gate_state", {}) == 1
    # OTel SDK >= 1.4x returns a tuple from get_finished_spans(); normalize.
    assert list(exporter.get_finished_spans()) == []

    await source.add("patio.com/serving=off")
    await _wait_cleared(source, "patio.com/serving=off")
    assert client.patches[-1] == {SERVING_LABEL_KEY: None}
    assert patio_registry.get_sample_value("patio_serving_gate_state", {}) == 0

    await source.add("patio.com/serving=on")
    await _wait_cleared(source, "patio.com/serving=on")
    assert client.patches[-1] == {SERVING_LABEL_KEY: "true"}
    assert patio_registry.get_sample_value("patio_serving_gate_state", {}) == 1

    await app.stop()
    names = [s.name for s in exporter.get_finished_spans()]
    assert names.count("patio.reconcile.pass") == 2
    assert "discovery_offboard" in names and "discovery_onboard" in names
    assert "engine_wait_ready" not in names


@pytest.mark.asyncio
async def test_application_idle_poll_emits_no_spans(monkeypatch, tmp_path):
    client = FakePodLabelClient()
    source = MemorySignalSource()
    exporter = InMemorySpanExporter()
    app = _app(monkeypatch, tmp_path, client, source, exporter)
    await app.start()
    await asyncio.sleep(0.05)  # 多轮空闲轮询
    await app.stop()
    assert list(exporter.get_finished_spans()) == []
    assert client.patches == []


@pytest.mark.asyncio
async def test_application_without_discovery_callbacks_reads_no_pod(monkeypatch, tmp_path):
    class CountingClient(FakePodLabelClient):
        def __init__(self):
            super().__init__()
            self.reads = 0

        async def get_labels(self):
            self.reads += 1
            return await super().get_labels()

    events_path = tmp_path / "router-only.yaml"
    events_path.write_text(
        """
event_callbacks:
  start:
    - engine_wait_ready
  hook:
    - signal: "patio.com/serving=off"
      callback: router_offboard
""",
        encoding="utf-8",
    )

    client = CountingClient()
    app = _app(
        monkeypatch,
        tmp_path,
        client,
        MemorySignalSource(),
        InMemorySpanExporter(),
        events_path=events_path,
    )
    await app.start()
    await app.stop()
    assert client.reads == 0
    assert client.patches == []
