# Load observation plane: SGLang `/v1/loads` read-only HTTP poll ->
# Prometheus gauges `sglang_load_*` on the shared patio_registry
# (metric names, labels and aggregation semantics are the contract).
#
# /v1/loads serves the rank-0 scheduler LoadSnapshot (SHM-backed) per DP
# rank; it is available without any engine flag. The internal KvMetrics
# ZMQ channel (scheduler -> tokenizer) is deliberately NOT tapped.
#
# Discipline (same as FpmBridge): this plane NEVER enters the serial event
# executor — poll and stale ticker are independent daemon threads;
# /metrics reads the registry. Gauges are latest-snapshot overwrite, not
# accumulators; idle holds the last snapshot.

from __future__ import annotations

import logging
import threading
import time

import requests
from prometheus_client import Counter, Gauge

logger = logging.getLogger(__name__)

LABELS = ["dp_rank"]

CORE_FIELDS = [
    "num_running_reqs",
    "num_waiting_reqs",
    "num_waiting_uncached_tokens",
    "num_used_tokens",
    "num_total_tokens",
    "num_active_tokens",
    "num_prealloc_ready_tokens",
    "max_total_num_tokens",
    "max_running_requests",
    "token_usage",
    "gen_throughput",
    "cache_hit_rate",
    "utilization",
]


class LoadPoller:
    def __init__(
        self,
        registry,
        engine_endpoint: str,
        interval: float = 5.0,
        max_age: float = 15.0,
    ) -> None:
        self.url = engine_endpoint.rstrip("/") + "/v1/loads"
        self.interval = interval
        self.max_age = max_age
        self._last_ts: dict[str, float] = {}
        self._stale: dict[str, bool] = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()

        self.gauges = {
            f: Gauge(
                f"sglang_load_{f}",
                f"Latest load snapshot {f}",
                LABELS,
                registry=registry,
            )
            for f in CORE_FIELDS
        }
        self.snapshot_ts = Gauge(
            "sglang_load_snapshot_timestamp_seconds",
            "Engine timestamp of the latest applied snapshot",
            LABELS,
            registry=registry,
        )
        self.stale = Gauge(
            "sglang_load_stale",
            "1 when the newest snapshot is older than max-age seconds",
            LABELS,
            registry=registry,
        )
        self.poll_errors = Counter(
            "sglang_load_poll_errors_total",
            "Failed polls or malformed snapshot payloads",
            registry=registry,
        )

    def _apply(self, loads: list) -> None:
        for load in loads:
            if not isinstance(load, dict):
                self.poll_errors.inc()
                continue
            dp_rank = str(load.get("dp_rank", 0))
            ts = load.get("timestamp")
            if not isinstance(ts, (int, float)) or isinstance(ts, bool):
                self.poll_errors.inc()
                continue
            labels = {"dp_rank": dp_rank}
            for f in CORE_FIELDS:
                v = load.get(f)
                if not isinstance(v, (int, float)) or isinstance(v, bool):
                    self.poll_errors.inc()
                    continue
                self.gauges[f].labels(**labels).set(v)
            self.snapshot_ts.labels(**labels).set(ts)
            with self._lock:
                if dp_rank not in self._last_ts:
                    self._stale[dp_rank] = False
                    self.stale.labels(**labels).set(0)
                self._last_ts[dp_rank] = ts
                if self._stale.get(dp_rank):
                    self._stale[dp_rank] = False
                    self.stale.labels(**labels).set(0)

    def _poll_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                resp = requests.get(self.url, params={"include": "core"}, timeout=3.0)
                resp.raise_for_status()
                loads = resp.json().get("loads")
                if not isinstance(loads, list):
                    self.poll_errors.inc()
                else:
                    self._apply(loads)
            except Exception:
                self.poll_errors.inc()
                logger.warning("load poll failed", exc_info=True)
            self._stop_event.wait(self.interval)

    def _stale_ticker(self) -> None:
        while not self._stop_event.wait(1.0):
            now = time.time()
            with self._lock:
                for dp_rank, ts in list(self._last_ts.items()):
                    if now - ts > self.max_age and not self._stale.get(dp_rank):
                        self._stale[dp_rank] = True
                        self.stale.labels(dp_rank=dp_rank).set(1)
                        logger.warning(
                            "load snapshot dp_rank=%s stale (>%.0fs)",
                            dp_rank,
                            self.max_age,
                        )

    def start(self) -> None:
        threading.Thread(target=self._poll_loop, daemon=True, name="patio-load-poll").start()
        threading.Thread(target=self._stale_ticker, daemon=True, name="patio-load-stale").start()
        logger.info(
            "load poller started, url %s interval %.1fs max-age %.0fs",
            self.url,
            self.interval,
            self.max_age,
        )

    def stop(self) -> None:
        self._stop_event.set()
