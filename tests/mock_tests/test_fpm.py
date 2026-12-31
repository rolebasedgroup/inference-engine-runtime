# Contract tests for the folded FPM observation plane (src/patio/metrics/fpm.py).
# Frames are produced with the vendored encode() and sent over a real ZMQ IPC
# PUB socket, mirroring the SGLang scheduler wire format (topic, 8B BE seq, msgpack).

import logging
import shutil
import tempfile
import time

import pytest
import zmq
from prometheus_client import REGISTRY, CollectorRegistry

from patio.app import _resolve_fpm_enabled
from patio.metrics.forward_pass_metrics import (
    ForwardPassMetrics,
    QueuedRequestMetrics,
    ScheduledRequestMetrics,
    encode,
)
from patio.metrics.fpm import FpmBridge, resolve_dp_ranks

LABELS = {"worker_id": "w1", "dp_rank": "0"}


def make_frame(counter: int, wall_time: float = 0.25) -> bytes:
    return encode(
        ForwardPassMetrics(
            worker_id="w1",
            dp_rank=0,
            counter_id=counter,
            wall_time=wall_time,
            scheduled_requests=ScheduledRequestMetrics(
                num_prefill_requests=2,
                sum_prefill_tokens=100,
                sum_prefill_kv_tokens=1714,
                num_decode_requests=5,
                sum_decode_kv_tokens=3121,
                var_prefill_length=1.5,
                var_decode_kv_tokens=2.5,
            ),
            queued_requests=QueuedRequestMetrics(
                num_prefill_requests=1,
                num_decode_requests=3,
                sum_prefill_tokens=50,
                sum_decode_kv_tokens=400,
                var_prefill_length=0.5,
                var_decode_kv_tokens=0.25,
            ),
        )
    )


def wait_sample(registry, name, labels, pred, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = registry.get_sample_value(name, labels)
        if v is not None and pred(v):
            return v
        time.sleep(0.02)
    raise AssertionError(f"{name}{labels} never satisfied predicate; last={registry.get_sample_value(name, labels)}")


def _make_bridge_env(relay=False):
    # short path: ZMQ IPC sun_path limit (~104 bytes)
    directory = tempfile.mkdtemp(prefix="fpmtest")
    ipc_base = f"ipc://{directory}/fpm"
    relay_endpoint = f"ipc://{directory}/relay" if relay else None
    registry = CollectorRegistry()
    bridge = FpmBridge(
        registry,
        ipc_base=ipc_base,
        dp_ranks="0",
        max_age=15.0,
        relay_endpoint=relay_endpoint,
    )
    ctx = zmq.Context()
    sub = None
    if relay:
        sub = ctx.socket(zmq.SUB)
        sub.setsockopt(zmq.SUBSCRIBE, b"")
        sub.connect(relay_endpoint)
    bridge.start()
    pub = ctx.socket(zmq.PUB)
    pub.bind(f"{ipc_base}.0")
    time.sleep(0.3)  # PUB/SUB slow joiner
    yield (bridge, registry, pub, sub) if relay else (bridge, registry, pub)
    bridge.stop()
    pub.close()
    if sub is not None:
        sub.close()
    ctx.term()
    shutil.rmtree(directory, ignore_errors=True)


@pytest.fixture()
def bridge_env():
    yield from _make_bridge_env()


@pytest.fixture()
def relay_env():
    yield from _make_bridge_env(relay=True)


def receive_relayed(sub, pub, payload: bytes, seq: int, timeout=5.0):
    """Resend until the relayed frame arrives; PUB drops frames sent before subscribers connect."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        pub.send_multipart([b"", seq.to_bytes(8, "big"), payload])
        if sub.poll(250):
            return sub.recv_multipart()
    raise AssertionError("frame was not relayed")


def send(pub, payload: bytes, seq: int) -> None:
    pub.send_multipart([b"", seq.to_bytes(8, "big"), payload])
    time.sleep(0.02)


def test_business_frame_updates_gauges(bridge_env):
    bridge, registry, pub = bridge_env
    send(pub, make_frame(1), 1)
    wait_sample(registry, "sglang_fpm_wall_time_seconds", LABELS, lambda v: v == 0.25)
    assert registry.get_sample_value("sglang_fpm_scheduled_num_prefill_requests", LABELS) == 2
    assert registry.get_sample_value("sglang_fpm_scheduled_sum_prefill_kv_tokens", LABELS) == 1714
    assert registry.get_sample_value("sglang_fpm_scheduled_num_decode_requests", LABELS) == 5
    assert registry.get_sample_value("sglang_fpm_scheduled_sum_decode_kv_tokens", LABELS) == 3121
    assert registry.get_sample_value("sglang_fpm_queued_num_prefill_requests", LABELS) == 1
    assert registry.get_sample_value("sglang_fpm_queued_num_decode_requests", LABELS) == 3
    assert registry.get_sample_value("sglang_fpm_stale", LABELS) == 0
    assert registry.get_sample_value("sglang_fpm_frame_timestamp_seconds", LABELS) > 0


def test_heartbeat_only_refreshes_timestamp(bridge_env):
    bridge, registry, pub = bridge_env
    send(pub, make_frame(1), 1)
    ts1 = wait_sample(registry, "sglang_fpm_frame_timestamp_seconds", LABELS, lambda v: v > 0)
    time.sleep(0.05)
    send(pub, make_frame(2, wall_time=0.0), 2)
    wait_sample(registry, "sglang_fpm_frame_timestamp_seconds", LABELS, lambda v: v > ts1)
    assert registry.get_sample_value("sglang_fpm_wall_time_seconds", LABELS) == 0.25
    assert registry.get_sample_value("sglang_fpm_scheduled_num_decode_requests", LABELS) == 5


def test_gap_counted(bridge_env):
    bridge, registry, pub = bridge_env
    send(pub, make_frame(1), 1)
    wait_sample(registry, "sglang_fpm_frame_timestamp_seconds", LABELS, lambda v: v > 0)
    send(pub, make_frame(5), 5)
    wait_sample(registry, "sglang_fpm_frame_gaps_total", LABELS, lambda v: v == 3)


def test_restart_rebase_no_gap(bridge_env):
    bridge, registry, pub = bridge_env
    send(pub, make_frame(5), 5)
    wait_sample(registry, "sglang_fpm_frame_timestamp_seconds", LABELS, lambda v: v > 0)
    send(pub, make_frame(2), 2)
    wait_sample(registry, "sglang_fpm_wall_time_seconds", LABELS, lambda v: v == 0.25)
    assert registry.get_sample_value("sglang_fpm_frame_gaps_total", LABELS) is None


def test_unknown_version_counted(bridge_env):
    bridge, registry, pub = bridge_env
    send(pub, b"not-msgpack", 1)
    wait_sample(registry, "sglang_fpm_unknown_version_total", None, lambda v: v == 1)
    bad_version = encode(ForwardPassMetrics(version=99, worker_id="w1"))
    send(pub, bad_version, 2)
    wait_sample(registry, "sglang_fpm_unknown_version_total", None, lambda v: v == 2)


def test_malformed_multipart_counted(bridge_env):
    bridge, registry, pub = bridge_env
    pub.send_multipart([b"", b"seq-only"])
    wait_sample(registry, "sglang_fpm_unknown_version_total", None, lambda v: v == 1)


def test_stale_and_recovery():
    directory = tempfile.mkdtemp(prefix="fpmtest")
    ipc_base = f"ipc://{directory}/fpm"
    registry = CollectorRegistry()
    bridge = FpmBridge(registry, ipc_base=ipc_base, dp_ranks="0", max_age=0.3)
    ctx = zmq.Context()
    pub = ctx.socket(zmq.PUB)
    pub.bind(f"{ipc_base}.0")
    bridge.start()
    time.sleep(0.3)
    try:
        send(pub, make_frame(1), 1)
        wait_sample(registry, "sglang_fpm_stale", LABELS, lambda v: v == 0)
        # ticker runs every 1s; stale flips within ~1.5s of silence
        wait_sample(registry, "sglang_fpm_stale", LABELS, lambda v: v == 1, timeout=6.0)
        send(pub, make_frame(2), 2)
        wait_sample(registry, "sglang_fpm_stale", LABELS, lambda v: v == 0)
    finally:
        bridge.stop()
        pub.close()
        ctx.term()
        shutil.rmtree(directory, ignore_errors=True)


def test_stale_ticker_survives_a_failed_pass(monkeypatch):
    registry = CollectorRegistry()
    bridge = FpmBridge(registry, ipc_base="ipc:///unused/fpm", dp_ranks="0")
    calls = []

    def mark(now):
        calls.append(now)
        if len(calls) == 1:
            raise RuntimeError("dictionary changed size during iteration")
        raise KeyboardInterrupt  # end the loop under test

    monkeypatch.setattr(bridge, "_mark_stale", mark)
    monkeypatch.setattr(bridge._stop_event, "wait", lambda timeout: False)
    with pytest.raises(KeyboardInterrupt):
        bridge._stale_ticker()
    assert len(calls) == 2


def test_registry_isolation(bridge_env):
    bridge, registry, pub = bridge_env
    send(pub, make_frame(1), 1)
    wait_sample(registry, "sglang_fpm_wall_time_seconds", LABELS, lambda v: v == 0.25)
    assert REGISTRY.get_sample_value("sglang_fpm_wall_time_seconds", LABELS) is None


@pytest.mark.parametrize(
    "flag,env,expected",
    [
        ("on", "false", True),
        ("off", "true", False),
        (None, "true", True),
        (None, "false", False),
        (None, None, False),
    ],
)
def test_resolve_fpm_enabled(monkeypatch, flag, env, expected):
    if env is None:
        monkeypatch.delenv("PATIO_FPM_ENABLED", raising=False)
    else:
        monkeypatch.setenv("PATIO_FPM_ENABLED", env)
    assert _resolve_fpm_enabled(flag) is expected


def test_relay_forwards_frames_byte_identical(relay_env):
    bridge, registry, pub, sub = relay_env
    frame = make_frame(1)
    assert receive_relayed(sub, pub, frame, 1) == [b"", (1).to_bytes(8, "big"), frame]


def test_relay_forwards_undecodable_frame(relay_env):
    bridge, registry, pub, sub = relay_env
    assert receive_relayed(sub, pub, b"not-msgpack", 1)[2] == b"not-msgpack"
    wait_sample(registry, "sglang_fpm_unknown_version_total", None, lambda v: v >= 1)


def test_relay_forwards_heartbeat(relay_env):
    bridge, registry, pub, sub = relay_env
    frame = make_frame(1, wall_time=0.0)
    assert receive_relayed(sub, pub, frame, 1)[2] == frame


def test_no_relay_socket_without_endpoint(bridge_env):
    bridge, registry, pub = bridge_env
    assert bridge._relay_pub is None


@pytest.mark.parametrize(
    "dp_size,group_size,worker_index,expected",
    [
        (4, None, None, [0, 1, 2, 3]),
        (1, None, None, [0]),
        (4, 2, 0, [0, 1]),
        (4, 2, 1, [2, 3]),
        (1, 3, 0, [0]),
        (1, 3, 1, []),
        (1, 3, 2, []),
        (3, 2, 0, []),
        (None, 4, 1, [0, 2]),
        (0, None, None, []),
        (-1, None, None, []),
        (4, 2, 5, []),
        (4, 2, -1, []),
        (4, None, 1, []),
        (4, None, 2, []),
    ],
)
def test_resolve_dp_ranks(dp_size, group_size, worker_index, expected):
    assert resolve_dp_ranks("0,2", dp_size, group_size, worker_index) == expected


def test_resolve_dp_ranks_rejects_non_integer_rank_list(caplog):
    with caplog.at_level(logging.ERROR, logger="patio.metrics.fpm"):
        assert resolve_dp_ranks("0,x", None, None, None) == []
    assert any("unsupported FPM subscription" in record.message for record in caplog.records)


def test_resolve_dp_ranks_logs_unsupported_values(caplog):
    with caplog.at_level(logging.ERROR, logger="patio.metrics.fpm"):
        assert resolve_dp_ranks("0", 0, None, None) == []
    assert any("unsupported FPM subscription" in record.message for record in caplog.records)


def test_bridge_subscribes_computed_ranks():
    directory = tempfile.mkdtemp(prefix="fpmtest")
    ipc_base = f"ipc://{directory}/fpm"
    relay_endpoint = f"ipc://{directory}/relay"
    registry = CollectorRegistry()
    bridge = FpmBridge(
        registry,
        ipc_base=ipc_base,
        dp_ranks="0",
        max_age=15.0,
        relay_endpoint=relay_endpoint,
        dp_size=2,
        group_size=2,
        worker_index=1,
    )
    assert bridge.dp_ranks == ["1"]
    ctx = zmq.Context()
    sub = ctx.socket(zmq.SUB)
    sub.setsockopt(zmq.SUBSCRIBE, b"")
    sub.connect(relay_endpoint)
    bridge.start()
    pub = ctx.socket(zmq.PUB)
    pub.bind(f"{ipc_base}.1")
    time.sleep(0.3)  # PUB/SUB slow joiner
    try:
        frame = make_frame(1)
        assert receive_relayed(sub, pub, frame, 1)[2] == frame
        wait_sample(registry, "sglang_fpm_wall_time_seconds", LABELS, lambda v: v == 0.25)
    finally:
        bridge.stop()
        pub.close()
        sub.close()
        ctx.term()
        shutil.rmtree(directory, ignore_errors=True)


def test_receive_loop_survives_a_frame_error(bridge_env, monkeypatch):
    bridge, registry, pub = bridge_env
    original = bridge.handle_frame
    calls = []

    def flaky(payload: bytes) -> None:
        calls.append(payload)
        if len(calls) == 1:
            raise ValueError("boom")
        original(payload)

    monkeypatch.setattr(bridge, "handle_frame", flaky)
    send(pub, make_frame(1), 1)
    send(pub, make_frame(2), 2)
    wait_sample(registry, "sglang_fpm_wall_time_seconds", LABELS, lambda v: v == 0.25)


def test_fpm_settings_defaults(monkeypatch):
    from patio.envs import get_fpm_settings

    for name in (
        "FPM_IPC_BASE",
        "FPM_RELAY_ENDPOINT",
        "FPM_DP_SIZE",
        "RBG_LWP_GROUP_SIZE",
        "RBG_LWP_WORKER_INDEX",
    ):
        monkeypatch.delenv(name, raising=False)
    assert get_fpm_settings() == {
        "ipc_base": None,
        "dp_ranks": "0",
        "max_age_seconds": 15.0,
        "relay_endpoint": "tcp://127.0.0.1:5559",
        "dp_size": None,
        "group_size": None,
        "worker_index": None,
    }


def test_start_fpm_bridge_passes_relay_and_dp_size(monkeypatch):
    from unittest.mock import MagicMock

    from patio.app import _start_fpm_bridge

    monkeypatch.setenv("FPM_IPC_BASE", "ipc:///tmp/fpm")
    monkeypatch.setenv("FPM_DP_SIZE", "4")
    monkeypatch.setenv("RBG_LWP_GROUP_SIZE", "2")
    monkeypatch.setenv("RBG_LWP_WORKER_INDEX", "1")
    bridge = MagicMock()
    factory = MagicMock(return_value=bridge)
    monkeypatch.setattr("patio.app.FpmBridge", factory)

    _start_fpm_bridge(logging.getLogger(__name__))

    assert factory.call_args.kwargs == {
        "ipc_base": "ipc:///tmp/fpm",
        "dp_ranks": "0",
        "max_age": 15.0,
        "relay_endpoint": "tcp://127.0.0.1:5559",
        "dp_size": 4,
        "group_size": 2,
        "worker_index": 1,
    }
    bridge.start.assert_called_once_with()


def test_start_fpm_bridge_rejects_non_integer_dp_size(monkeypatch):
    from patio.app import _start_fpm_bridge

    monkeypatch.setenv("FPM_IPC_BASE", "ipc:///tmp/fpm")
    monkeypatch.setenv("FPM_DP_SIZE", "four")
    with pytest.raises(SystemExit):
        _start_fpm_bridge(logging.getLogger(__name__))


def test_start_fpm_bridge_rejects_non_numeric_max_age(monkeypatch):
    from patio.app import _start_fpm_bridge

    monkeypatch.setenv("FPM_IPC_BASE", "ipc:///tmp/fpm")
    monkeypatch.setenv("FPM_MAX_AGE_SECONDS", "soon")
    with pytest.raises(SystemExit):
        _start_fpm_bridge(logging.getLogger(__name__))
