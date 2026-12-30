# KV observation plane: SGLang scheduler KV block events ZMQ PUB ->
# Prometheus aggregates `sglang_kv_*` on the shared patio_registry,
# plus a byte-verbatim re-PUB of the raw event stream for KV-aware
# gateway scorers; metric names, labels and aggregation semantics are the
# contract and are locked.
#
# Schema vendored from dynamo deploy/observability/kv-events/kv_events_schema.py
# (authority; aligned with SGLang v0.5.21). Contract (names/labels/semantics) locked.
#
# Discipline (same as FpmBridge): this plane NEVER enters the serial event
# executor — recv is an independent daemon thread; /metrics reads the registry.
# Unlike FPM there is NO stale gauge: an idle engine legitimately emits no
# block events, so "no events for a while" is healthy, not a fault.

from __future__ import annotations

import logging
import threading

import zmq
from prometheus_client import Counter, Gauge

from patio.metrics.kv_events_schema import (
    AllBlocksCleared,
    BlockRemoved,
    BlockStored,
    EventBatch,
    decode,
)

logger = logging.getLogger(__name__)

LABELS = ["dp_rank"]


class StreamState:
    def __init__(self) -> None:
        self.last_seq: int | None = None
        self.cached_blocks: int = 0


class KvEventBridge:
    def __init__(
        self,
        registry,
        sub_endpoint: str = "tcp://127.0.0.1:5557",
        relay_endpoint: str = "tcp://127.0.0.1:5558",
    ) -> None:
        self.sub_endpoint = sub_endpoint
        self.relay_endpoint = relay_endpoint
        self._states: dict[int, StreamState] = {}
        self._states_lock = threading.Lock()

        self.blocks_stored = Counter(
            "sglang_kv_blocks_stored_total",
            "Block hashes stored (sum of BlockStored.block_hashes lengths)",
            LABELS,
            registry=registry,
        )
        self.blocks_removed = Counter(
            "sglang_kv_blocks_removed_total",
            "Block hashes removed (sum of BlockRemoved.block_hashes lengths)",
            LABELS,
            registry=registry,
        )
        self.cache_clears = Counter(
            "sglang_kv_cache_clears_total",
            "AllBlocksCleared events",
            LABELS,
            registry=registry,
        )
        self.cached_blocks = Gauge(
            "sglang_kv_cached_blocks",
            "Approximate cached blocks (stored - removed, reset on clear; no dedup, clamped at 0)",
            LABELS,
            registry=registry,
        )
        self.seq_gaps = Counter(
            "sglang_kv_seq_gaps_total",
            "Publisher sequence gaps (PUB backpressure drops / restarts)",
            LABELS,
            registry=registry,
        )
        self.decode_errors = Counter(
            "sglang_kv_decode_errors_total",
            "Undecodable or unknown-type batches (never silently dropped; raw bytes are still relayed)",
            registry=registry,
        )
        self.last_event_ts = Gauge(
            "sglang_kv_last_event_timestamp_seconds",
            "Engine timestamp of the latest decoded batch (idle = no events is healthy; there is no stale gauge)",
            LABELS,
            registry=registry,
        )

    def handle_batch(self, batch: EventBatch, seq: int) -> None:
        dp_rank = batch.attn_dp_rank if batch.attn_dp_rank is not None else 0
        labels = {"dp_rank": str(dp_rank)}
        with self._states_lock:
            st = self._states.setdefault(dp_rank, StreamState())
            if st.last_seq is not None:
                if seq > st.last_seq + 1:
                    self.seq_gaps.labels(**labels).inc(seq - st.last_seq - 1)
                # seq < last means publisher restarted; rebase without a gap
            st.last_seq = seq
            self.last_event_ts.labels(**labels).set(batch.ts)
            for event in batch.events:
                if isinstance(event, BlockStored):
                    n = len(event.block_hashes)
                    self.blocks_stored.labels(**labels).inc(n)
                    st.cached_blocks += n
                elif isinstance(event, BlockRemoved):
                    n = len(event.block_hashes)
                    self.blocks_removed.labels(**labels).inc(n)
                    st.cached_blocks = max(0, st.cached_blocks - n)
                elif isinstance(event, AllBlocksCleared):
                    self.cache_clears.labels(**labels).inc()
                    st.cached_blocks = 0
            self.cached_blocks.labels(**labels).set(st.cached_blocks)

    def _recv_loop(self, sub: zmq.Socket, pub: zmq.Socket) -> None:
        while True:
            try:
                parts = sub.recv_multipart()
                if len(parts) != 3:
                    self.decode_errors.inc()
                    continue
                # Relay raw bytes BEFORE decoding: decode failure must never
                # block or alter the forwarded stream.
                pub.send_multipart(parts)
                batch = decode(parts[2])
                if batch is None:
                    self.decode_errors.inc()
                    continue
                self.handle_batch(batch, int.from_bytes(parts[1], "big"))
            except zmq.error.ZMQError as e:
                logger.error("KV receive loop stopped: %s", e)
                return
            except Exception:
                logger.exception("KV event handling failed; event dropped")

    def start(self) -> None:
        ctx = zmq.Context()
        pub = ctx.socket(zmq.PUB)
        pub.bind(self.relay_endpoint)
        sub = ctx.socket(zmq.SUB)
        sub.setsockopt(zmq.SUBSCRIBE, b"")
        sub.connect(self.sub_endpoint)
        threading.Thread(
            target=self._recv_loop,
            args=(sub, pub),
            daemon=True,
            name="patio-kv-recv",
        ).start()
        logger.info(
            "kv bridge started, sub %s relay %s",
            self.sub_endpoint,
            self.relay_endpoint,
        )
