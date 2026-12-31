# Contract tests for the KV observation plane (src/patio/metrics/kv_events.py).
# Batches are produced with the vendored encode() and sent over a real ZMQ TCP
# PUB socket, mirroring the SGLang scheduler wire format (topic, 8B BE seq,
# msgpack EventBatch). The relay must forward raw bytes verbatim.

import socket
import time

import msgspec
import pytest
import zmq
from prometheus_client import REGISTRY, CollectorRegistry

from patio.app import _resolve_plane_enabled
from patio.metrics.kv_events import KvEventBridge
from patio.metrics.kv_events_schema import (
    AllBlocksCleared,
    BlockRemoved,
    BlockStored,
    EventBatch,
    encode,
)

LABELS = {"dp_rank": "0"}


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def stored(hashes, parent=None, tokens=None) -> BlockStored:
    return BlockStored(
        block_hashes=hashes,
        parent_block_hash=parent,
        token_ids=tokens if tokens is not None else [1] * len(hashes),
        block_size=16,
        lora_id=None,
    )


def make_batch(events, ts=None, dp_rank=0) -> bytes:
    return encode(EventBatch(ts=ts if ts is not None else time.time(), events=events, attn_dp_rank=dp_rank))


def wait_sample(registry, name, labels, pred, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = registry.get_sample_value(name, labels)
        if v is not None and pred(v):
            return v
        time.sleep(0.02)
    raise AssertionError(f"{name}{labels} never satisfied predicate; last={registry.get_sample_value(name, labels)}")


@pytest.fixture()
def bridge_env():
    engine_port = free_port()
    relay_port = free_port()
    registry = CollectorRegistry()
    bridge = KvEventBridge(
        registry,
        sub_endpoint=f"tcp://127.0.0.1:{engine_port}",
        relay_endpoint=f"tcp://127.0.0.1:{relay_port}",
    )
    ctx = zmq.Context()
    pub = ctx.socket(zmq.PUB)
    pub.bind(f"tcp://127.0.0.1:{engine_port}")
    bridge.start()
    time.sleep(0.3)  # PUB/SUB slow joiner
    yield bridge, registry, pub, relay_port, ctx
    pub.close()
    ctx.term()


def send(pub, payload: bytes, seq: int) -> None:
    pub.send_multipart([b"", seq.to_bytes(8, "big"), payload])
    time.sleep(0.02)


def test_aggregates_and_cached_blocks(bridge_env):
    bridge, registry, pub, _, _ = bridge_env
    send(pub, make_batch([stored([1, 2, 3]), stored([4], parent=3)]), 1)
    wait_sample(registry, "sglang_kv_blocks_stored_total", LABELS, lambda v: v == 4)
    assert registry.get_sample_value("sglang_kv_cached_blocks", LABELS) == 4
    send(pub, make_batch([BlockRemoved(block_hashes=[2])]), 2)
    wait_sample(registry, "sglang_kv_blocks_removed_total", LABELS, lambda v: v == 1)
    assert registry.get_sample_value("sglang_kv_cached_blocks", LABELS) == 3
    send(pub, make_batch([AllBlocksCleared()]), 3)
    wait_sample(registry, "sglang_kv_cache_clears_total", LABELS, lambda v: v == 1)
    assert registry.get_sample_value("sglang_kv_cached_blocks", LABELS) == 0
    assert registry.get_sample_value("sglang_kv_last_event_timestamp_seconds", LABELS) > 0


def test_cached_blocks_clamped_at_zero(bridge_env):
    bridge, registry, pub, _, _ = bridge_env
    # late joiner: removes without prior stores must not go negative
    send(pub, make_batch([BlockRemoved(block_hashes=[9, 10])]), 1)
    wait_sample(registry, "sglang_kv_blocks_removed_total", LABELS, lambda v: v == 2)
    assert registry.get_sample_value("sglang_kv_cached_blocks", LABELS) == 0


def test_relay_byte_parity(bridge_env):
    bridge, registry, pub, relay_port, ctx = bridge_env
    sub = ctx.socket(zmq.SUB)
    sub.setsockopt(zmq.SUBSCRIBE, b"")
    sub.connect(f"tcp://127.0.0.1:{relay_port}")
    time.sleep(0.3)
    try:
        payload = make_batch([stored([7, 8])])
        frame = [b"", (42).to_bytes(8, "big"), payload]
        pub.send_multipart(frame)
        sub.setsockopt(zmq.RCVTIMEO, 5000)
        relayed = sub.recv_multipart()
        assert relayed == frame
        wait_sample(registry, "sglang_kv_blocks_stored_total", LABELS, lambda v: v == 2)
    finally:
        sub.close()


def test_relay_survives_decode_failure(bridge_env):
    bridge, registry, pub, relay_port, ctx = bridge_env
    sub = ctx.socket(zmq.SUB)
    sub.setsockopt(zmq.SUBSCRIBE, b"")
    sub.connect(f"tcp://127.0.0.1:{relay_port}")
    time.sleep(0.3)
    try:
        frame = [b"", (1).to_bytes(8, "big"), b"not-msgpack"]
        pub.send_multipart(frame)
        sub.setsockopt(zmq.RCVTIMEO, 5000)
        assert sub.recv_multipart() == frame
        wait_sample(registry, "sglang_kv_decode_errors_total", None, lambda v: v == 1)
    finally:
        sub.close()


def test_gap_counted(bridge_env):
    bridge, registry, pub, _, _ = bridge_env
    send(pub, make_batch([stored([1])]), 1)
    wait_sample(registry, "sglang_kv_blocks_stored_total", LABELS, lambda v: v == 1)
    send(pub, make_batch([stored([2])]), 5)
    wait_sample(registry, "sglang_kv_seq_gaps_total", LABELS, lambda v: v == 3)


def test_restart_rebase_no_gap(bridge_env):
    bridge, registry, pub, _, _ = bridge_env
    send(pub, make_batch([stored([1])]), 5)
    wait_sample(registry, "sglang_kv_blocks_stored_total", LABELS, lambda v: v == 1)
    send(pub, make_batch([stored([2])]), 2)
    wait_sample(registry, "sglang_kv_blocks_stored_total", LABELS, lambda v: v == 2)
    assert registry.get_sample_value("sglang_kv_seq_gaps_total", LABELS) is None


def test_unknown_event_type_counted(bridge_env):
    bridge, registry, pub, _, _ = bridge_env
    # hand-rolled positional array with a future tagged event type
    future = msgspec.msgpack.encode([time.time(), [{"type": "FutureEvent", "x": 1}], 0])
    send(pub, future, 1)
    wait_sample(registry, "sglang_kv_decode_errors_total", None, lambda v: v == 1)


def test_malformed_multipart_counted(bridge_env):
    bridge, registry, pub, _, _ = bridge_env
    pub.send_multipart([b"", b"seq-only"])
    wait_sample(registry, "sglang_kv_decode_errors_total", None, lambda v: v == 1)


def test_dp_rank_label(bridge_env):
    bridge, registry, pub, _, _ = bridge_env
    send(pub, make_batch([stored([1])], dp_rank=2), 1)
    wait_sample(registry, "sglang_kv_blocks_stored_total", {"dp_rank": "2"}, lambda v: v == 1)


def test_registry_isolation(bridge_env):
    bridge, registry, pub, _, _ = bridge_env
    send(pub, make_batch([stored([1])]), 1)
    wait_sample(registry, "sglang_kv_blocks_stored_total", LABELS, lambda v: v == 1)
    assert REGISTRY.get_sample_value("sglang_kv_blocks_stored_total", LABELS) is None


def test_receive_loop_survives_a_handling_error(bridge_env, monkeypatch):
    bridge, registry, pub, _, _ = bridge_env
    original = bridge.handle_batch
    calls = []

    def flaky(batch, seq: int) -> None:
        calls.append(seq)
        if len(calls) == 1:
            raise ValueError("boom")
        original(batch, seq)

    monkeypatch.setattr(bridge, "handle_batch", flaky)
    send(pub, make_batch([stored([1])]), 1)
    send(pub, make_batch([stored([2])]), 2)
    wait_sample(registry, "sglang_kv_blocks_stored_total", LABELS, lambda v: v == 1)
    assert calls == [1, 2]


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
def test_resolve_plane_enabled(monkeypatch, flag, env, expected):
    for var in ("PATIO_LOAD_ENABLED", "PATIO_KV_ENABLED"):
        if env is None:
            monkeypatch.delenv(var, raising=False)
        else:
            monkeypatch.setenv(var, env)
        assert _resolve_plane_enabled(flag, var) is expected
