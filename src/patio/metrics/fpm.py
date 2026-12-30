# FPM observation plane: SGLang scheduler Forward Pass Metrics ZMQ PUB ->
# Prometheus gauges `sglang_fpm_*` on the shared patio_registry.
#
# Ported verbatim (semantics-preserving) from the standalone fpm-bridge sidecar
# (dynamo deploy/observability/fpm-bridge/fpm_bridge.py); the only structural
# change is registry parametrization + daemon threads instead of a dedicated
# HTTP server. Contract (names/labels/heartbeat/stale/gap/rebase) is locked.
# Patio-only additions, absent upstream: `relay_endpoint` (re-publish every raw
# frame on a ZMQ PUB socket) and `resolve_dp_ranks` (derive the subscribed ranks
# from FPM_DP_SIZE). Neither touches the gauges or the decode path.
#
# Discipline: this plane NEVER enters the serial event executor — recv and
# stale ticker are independent daemon threads; /metrics reads the registry.

from __future__ import annotations

import logging
import threading
import time

import zmq
from prometheus_client import Counter, Gauge

from patio.metrics.forward_pass_metrics import decode

logger = logging.getLogger(__name__)


def resolve_dp_ranks(
    dp_ranks: str,
    dp_size: int | None,
    group_size: int | None,
    worker_index: int | None,
) -> list[int]:
    """DP ranks this pod subscribes to.

    dp_size unset: the comma-separated list in dp_ranks.
    One pod per replica: every rank.
    Several pods and dp_size divisible by the pod count: a contiguous block per pod.
    Several pods and dp_size == 1: rank 0 on the leader pod only.
    worker_index outside [0, pods), or any other case: unsupported, subscribe to no rank.
    """
    if dp_size is None:
        try:
            return [int(r) for r in dp_ranks.split(",") if r.strip()]
        except ValueError:
            logger.error("unsupported FPM subscription: FPM_DP_RANKS=%r", dp_ranks)
            return []
    pods = group_size if group_size and group_size > 0 else 1
    index = worker_index or 0
    if dp_size < 1 or (worker_index is not None and worker_index < 0) or index >= pods:
        logger.error(
            "unsupported FPM subscription: FPM_DP_SIZE=%d, pods=%d, worker_index=%d",
            dp_size,
            pods,
            index,
        )
        return []
    if pods == 1:
        return list(range(dp_size))
    if dp_size % pods == 0:
        per_pod = dp_size // pods
        start = index * per_pod
        return list(range(start, start + per_pod))
    if dp_size == 1:
        return [0] if index == 0 else []
    logger.error(
        "unsupported FPM subscription: FPM_DP_SIZE=%d, pods=%d, worker_index=%d",
        dp_size,
        pods,
        index,
    )
    return []


LABELS = ["worker_id", "dp_rank"]

SCHEDULED_FIELDS = [
    "num_prefill_requests",
    "sum_prefill_tokens",
    "sum_prefill_kv_tokens",
    "num_decode_requests",
    "sum_decode_kv_tokens",
    "var_prefill_length",
    "var_decode_kv_tokens",
]
# queued has no sum_prefill_kv_tokens (schema verified)
QUEUED_FIELDS = [
    "num_prefill_requests",
    "num_decode_requests",
    "sum_prefill_tokens",
    "sum_decode_kv_tokens",
    "var_prefill_length",
    "var_decode_kv_tokens",
]


class StreamState:
    def __init__(self) -> None:
        self.last_counter: int | None = None
        self.last_frame: float = 0.0
        self.is_stale: bool = False


class FpmBridge:
    def __init__(
        self,
        registry,
        ipc_base: str,
        dp_ranks: str = "0",
        max_age: float = 15.0,
        relay_endpoint: str | None = None,
        dp_size: int | None = None,
        group_size: int | None = None,
        worker_index: int | None = None,
    ) -> None:
        self.ipc_base = ipc_base
        self.relay_endpoint = relay_endpoint
        self._relay_pub: zmq.Socket | None = None
        self.dp_ranks = [str(r) for r in resolve_dp_ranks(dp_ranks, dp_size, group_size, worker_index)]
        self.max_age = max_age
        self._states: dict[tuple[str, int], StreamState] = {}
        self._stop_event = threading.Event()

        self.wall_time = Gauge(
            "sglang_fpm_wall_time_seconds",
            "Latest pass wall time (CUDA event); heartbeat does not update",
            LABELS,
            registry=registry,
        )
        self.scheduled = {
            f: Gauge(
                f"sglang_fpm_scheduled_{f}",
                f"Latest pass scheduled {f}",
                LABELS,
                registry=registry,
            )
            for f in SCHEDULED_FIELDS
        }
        self.queued = {
            f: Gauge(
                f"sglang_fpm_queued_{f}",
                f"Latest pass queued {f}",
                LABELS,
                registry=registry,
            )
            for f in QUEUED_FIELDS
        }
        self.frame_ts = Gauge(
            "sglang_fpm_frame_timestamp_seconds",
            "Latest frame arrival time (heartbeat refreshes)",
            LABELS,
            registry=registry,
        )
        self.stale = Gauge(
            "sglang_fpm_stale",
            "1 when no frame for max-age seconds; business gauges stop updating",
            LABELS,
            registry=registry,
        )
        self.gaps = Counter(
            "sglang_fpm_frame_gaps_total",
            "counter_id gaps (NOBLOCK backpressure drops / restarts)",
            LABELS,
            registry=registry,
        )
        self.unknown_version = Counter(
            "sglang_fpm_unknown_version_total",
            "Undecodable or unknown-version frames (never silently dropped)",
            registry=registry,
        )

    def handle_frame(self, payload: bytes) -> None:
        frame = decode(payload)
        if frame is None:
            self.unknown_version.inc()
            return
        key = (frame.worker_id, frame.dp_rank)
        is_new = key not in self._states
        st = self._states.setdefault(key, StreamState())
        labels = {"worker_id": frame.worker_id, "dp_rank": str(frame.dp_rank)}
        if is_new:
            self.stale.labels(**labels).set(0)

        if st.last_counter is not None:
            if frame.counter_id > st.last_counter + 1:
                self.gaps.labels(**labels).inc(frame.counter_id - st.last_counter - 1)
            # counter_id < last means publisher restarted; rebase without counting a gap
        st.last_counter = frame.counter_id
        st.last_frame = time.time()
        self.frame_ts.labels(**labels).set(st.last_frame)
        if st.is_stale:
            st.is_stale = False
            self.stale.labels(**labels).set(0)

        # heartbeat carries no finished pass: refresh liveness only, keep last business values
        if frame.wall_time == 0.0:
            return
        self.wall_time.labels(**labels).set(frame.wall_time)
        for f in SCHEDULED_FIELDS:
            self.scheduled[f].labels(**labels).set(getattr(frame.scheduled_requests, f))
        for f in QUEUED_FIELDS:
            self.queued[f].labels(**labels).set(getattr(frame.queued_requests, f))

    def _stale_ticker(self) -> None:
        # The receive thread mutates _states concurrently; one failed pass must
        # not silence stale detection for the rest of the process.
        while not self._stop_event.wait(1.0):
            try:
                self._mark_stale(time.time())
            except Exception:
                logger.exception("FPM stale check failed; retrying next tick")

    def _mark_stale(self, now: float) -> None:
        for (worker_id, dp_rank), st in list(self._states.items()):
            if now - st.last_frame > self.max_age and not st.is_stale:
                st.is_stale = True
                self.stale.labels(worker_id=worker_id, dp_rank=str(dp_rank)).set(1)
                logger.warning("stream %s/%s stale (>%.0fs)", worker_id, dp_rank, self.max_age)

    def _recv_loop(self, sub: zmq.Socket) -> None:
        while True:
            try:
                parts = sub.recv_multipart()
                # Relay the raw frames before decoding so undecodable frames are forwarded too.
                if self._relay_pub is not None:
                    self._relay_pub.send_multipart(parts)
                if len(parts) != 3:
                    self.unknown_version.inc()
                    continue
                self.handle_frame(parts[2])
            except zmq.error.ZMQError as e:
                logger.error("FPM receive loop stopped: %s", e)
                return
            except Exception:
                logger.exception("FPM frame handling failed; frame dropped")

    def start(self) -> None:
        ctx = zmq.Context()
        if self.relay_endpoint:
            self._relay_pub = ctx.socket(zmq.PUB)
            self._relay_pub.bind(self.relay_endpoint)
            logger.info("fpm relay bound %s", self.relay_endpoint)
        sub = ctx.socket(zmq.SUB)
        sub.setsockopt(zmq.SUBSCRIBE, b"")
        for rank in self.dp_ranks:
            endpoint = f"{self.ipc_base}.{rank}"
            sub.connect(endpoint)
            logger.info("fpm subscribed %s", endpoint)
        threading.Thread(target=self._stale_ticker, daemon=True, name="patio-fpm-stale").start()
        threading.Thread(target=self._recv_loop, args=(sub,), daemon=True, name="patio-fpm-recv").start()
        logger.info("fpm bridge started, max-age %.0fs", self.max_age)

    def stop(self) -> None:
        """Stop the stale ticker; the receive thread ends with its ZMQ context."""
        self._stop_event.set()
