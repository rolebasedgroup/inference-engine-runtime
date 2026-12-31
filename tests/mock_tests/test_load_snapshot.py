# Contract tests for the load observation plane (src/patio/metrics/load_snapshot.py).
# A local http.server stands in for the engine /v1/loads endpoint.

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from prometheus_client import REGISTRY, CollectorRegistry

from patio.metrics.load_snapshot import CORE_FIELDS, LoadPoller

LABELS = {"dp_rank": "0"}

SNAPSHOT = {
    "timestamp": time.time(),
    "dp_rank": 0,
    "num_running_reqs": 3,
    "num_waiting_reqs": 2,
    "num_waiting_uncached_tokens": 128,
    "num_used_tokens": 4096,
    "num_total_tokens": 8192,
    "num_active_tokens": 4000,
    "num_prealloc_ready_tokens": 96,
    "max_total_num_tokens": 789277,
    "max_running_requests": 89,
    "token_usage": 0.5,
    "gen_throughput": 120.5,
    "cache_hit_rate": 0.25,
    "utilization": 0.75,
}


class FakeEngine:
    """Mutable /v1/loads stand-in; set .body / .status between polls."""

    def __init__(self):
        self.body = {"loads": [dict(SNAPSHOT)]}
        self.status = 200
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if not self.path.startswith("/v1/loads"):
                    self.send_response(404)
                    self.end_headers()
                    return
                payload = json.dumps(outer.body).encode()
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def wait_sample(registry, name, labels, pred, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = registry.get_sample_value(name, labels)
        if v is not None and pred(v):
            return v
        time.sleep(0.02)
    raise AssertionError(f"{name}{labels} never satisfied predicate; last={registry.get_sample_value(name, labels)}")


@pytest.fixture()
def poller_env():
    engine = FakeEngine()
    registry = CollectorRegistry()
    poller = LoadPoller(
        registry,
        engine_endpoint=f"http://127.0.0.1:{engine.port}",
        interval=0.05,
        max_age=15.0,
    )
    poller.start()
    yield poller, registry, engine
    poller.stop()
    engine.stop()


def test_core_gauges(poller_env):
    poller, registry, engine = poller_env
    wait_sample(registry, "sglang_load_num_running_reqs", LABELS, lambda v: v == 3)
    for f in CORE_FIELDS:
        assert registry.get_sample_value(f"sglang_load_{f}", LABELS) == SNAPSHOT[f]
    assert registry.get_sample_value("sglang_load_snapshot_timestamp_seconds", LABELS) == SNAPSHOT["timestamp"]
    assert registry.get_sample_value("sglang_load_stale", LABELS) == 0


def test_latest_snapshot_overwrites(poller_env):
    poller, registry, engine = poller_env
    wait_sample(registry, "sglang_load_num_running_reqs", LABELS, lambda v: v == 3)
    engine.body = {"loads": [dict(SNAPSHOT, num_running_reqs=7, timestamp=time.time())]}
    wait_sample(registry, "sglang_load_num_running_reqs", LABELS, lambda v: v == 7)


def test_multi_dp_rank(poller_env):
    poller, registry, engine = poller_env
    engine.body = {
        "loads": [
            dict(SNAPSHOT),
            dict(SNAPSHOT, dp_rank=1, num_running_reqs=9),
        ]
    }
    wait_sample(registry, "sglang_load_num_running_reqs", {"dp_rank": "1"}, lambda v: v == 9)
    assert registry.get_sample_value("sglang_load_num_running_reqs", LABELS) == 3


def test_stale_and_recovery():
    engine = FakeEngine()
    registry = CollectorRegistry()
    poller = LoadPoller(
        registry,
        engine_endpoint=f"http://127.0.0.1:{engine.port}",
        interval=0.05,
        max_age=0.3,
    )
    engine.body = {"loads": [dict(SNAPSHOT, timestamp=time.time() - 100)]}
    poller.start()
    try:
        wait_sample(registry, "sglang_load_stale", LABELS, lambda v: v == 1, timeout=6.0)
        engine.body = {"loads": [dict(SNAPSHOT, timestamp=time.time())]}
        wait_sample(registry, "sglang_load_stale", LABELS, lambda v: v == 0)
    finally:
        poller.stop()
        engine.stop()


def test_http_error_counted(poller_env):
    poller, registry, engine = poller_env
    engine.status = 500
    wait_sample(registry, "sglang_load_poll_errors_total", None, lambda v: v >= 1)


def test_malformed_payload_counted(poller_env):
    poller, registry, engine = poller_env
    engine.body = {"no_loads_key": True}
    wait_sample(registry, "sglang_load_poll_errors_total", None, lambda v: v >= 1)


def test_missing_field_counted_others_applied(poller_env):
    poller, registry, engine = poller_env
    broken = dict(SNAPSHOT)
    del broken["utilization"]
    engine.body = {"loads": [broken]}
    wait_sample(registry, "sglang_load_poll_errors_total", None, lambda v: v >= 1)
    wait_sample(registry, "sglang_load_num_running_reqs", LABELS, lambda v: v == 3)
    assert registry.get_sample_value("sglang_load_utilization", LABELS) is None


def test_registry_isolation(poller_env):
    poller, registry, engine = poller_env
    wait_sample(registry, "sglang_load_num_running_reqs", LABELS, lambda v: v == 3)
    assert REGISTRY.get_sample_value("sglang_load_num_running_reqs", LABELS) is None
