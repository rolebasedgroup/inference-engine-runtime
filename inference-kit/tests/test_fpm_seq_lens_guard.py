import contextlib
import io
import sys
import types
import unittest
from unittest import mock

from inference_kit import registry
from inference_kit.features._observability import fpm_seq_lens_guard as fsg

#: Stands in for sglang.srt.managers.scheduler_components.metrics_reporter:
#: ``_build_scheduled_request_metrics`` walks ``batch.seq_lens_cpu`` on decode
#: batches the way the deployed engine does, with no None check.
FAKE_SGLANG = """
import types

bound = []


class _FpmPublisherThread:
    def __init__(self, endpoint, worker_id, dp_rank):
        if endpoint in bound:
            raise ZMQError(f"Address already in use (addr='{endpoint}')")
        bound.append(endpoint)
        self.published = []

    def publish(self, metrics):
        self.published.append(metrics)


def get_parallel():
    return PARALLEL


class SchedulerMetricsReporter:
    def __init__(self):
        self.scheduler = types.SimpleNamespace()
        self.forward_pass_device_timer = None
        self._init_fpm()

    def _init_fpm(self):
        self.scheduler.enable_fpm = False
        dp_rank = get_parallel().dp_rank
        dp_rank = dp_rank if dp_rank is not None else 0
        endpoint = f"ipc:///var/run/sglang-fpm/fpm.{dp_rank}"
        self.scheduler._fpm_publisher = _FpmPublisherThread(endpoint, "w", dp_rank)
        self.scheduler.enable_fpm = True

    def _emit_forward_pass_metrics(self, batch, result=None):
        if not self.scheduler.enable_fpm:
            return
        self._build_scheduled_request_metrics(batch)
        self.scheduler._fpm_publisher.publish("fpm")

    def _build_scheduled_request_metrics(self, batch):
        num_decode_requests = 0
        if batch.forward_mode.is_decode():
            for sl in batch.seq_lens_cpu:
                num_decode_requests += 1
        return num_decode_requests
"""

PACKAGES = (
    "sglang",
    "sglang.srt",
    "sglang.srt.managers",
    "sglang.srt.managers.scheduler_components",
)
MODULE = PACKAGES[-1] + ".metrics_reporter"


class Mode:
    def __init__(self, name):
        self.name = name

    def is_decode(self):
        return self.name == "decode"

    def is_extend(self):
        return self.name == "extend"

    def is_mixed(self):
        return self.name == "mixed"


def batch(mode, seq_lens_cpu):
    return types.SimpleNamespace(forward_mode=Mode(mode), seq_lens_cpu=seq_lens_cpu)


def install_fake_sglang(test, source=FAKE_SGLANG):
    module = types.ModuleType(MODULE)
    exec(compile(source, MODULE, "exec"), module.__dict__)
    modules = {name: types.ModuleType(name) for name in PACKAGES}
    modules[MODULE] = module
    patcher = mock.patch.dict(sys.modules, modules)
    patcher.start()
    test.addCleanup(patcher.stop)
    return module


def start_reporter(module):
    module.PARALLEL = types.SimpleNamespace(dp_rank=0)
    return module.SchedulerMetricsReporter()


def ctx_env(env):
    return registry.Context(engine="sglang", argv=(), env=env)


class TestDecodeBatchWithoutSeqLens(unittest.TestCase):
    def setUp(self):
        self.module = install_fake_sglang(self)

    def test_engine_alone_crashes(self):
        reporter = start_reporter(self.module)

        with self.assertRaises(TypeError):
            reporter._emit_forward_pass_metrics(batch("decode", None))

    def test_guard_skips_the_emission_and_says_so(self):
        fsg.apply(ctx_env({}))
        reporter = start_reporter(self.module)
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr):
            reporter._emit_forward_pass_metrics(batch("decode", None))

        self.assertEqual(reporter.scheduler._fpm_publisher.published, [])
        self.assertIn("fpm_seq_lens_guard", stderr.getvalue())
        self.assertIn("seq_lens_cpu", stderr.getvalue())

    def test_warns_once_per_process(self):
        fsg.apply(ctx_env({}))
        reporter = start_reporter(self.module)
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr):
            reporter._emit_forward_pass_metrics(batch("decode", None))
            reporter._emit_forward_pass_metrics(batch("decode", None))

        self.assertEqual(stderr.getvalue().count("fpm_seq_lens_guard"), 1)


class TestOtherBatches(unittest.TestCase):
    def setUp(self):
        self.module = install_fake_sglang(self)

    def test_decode_batch_with_seq_lens_is_reported_by_the_engine(self):
        fsg.apply(ctx_env({}))
        reporter = start_reporter(self.module)

        reporter._emit_forward_pass_metrics(batch("decode", [3, 5]))

        self.assertEqual(reporter.scheduler._fpm_publisher.published, ["fpm"])

    def test_prefill_batch_without_seq_lens_is_left_to_the_engine(self):
        fsg.apply(ctx_env({}))
        reporter = start_reporter(self.module)
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr):
            reporter._emit_forward_pass_metrics(batch("extend", None))

        self.assertEqual(reporter.scheduler._fpm_publisher.published, ["fpm"])
        self.assertEqual(stderr.getvalue(), "")

    def test_result_argument_is_passed_through(self):
        module = self.module
        engine_emit = module.SchedulerMetricsReporter.__dict__["_emit_forward_pass_metrics"]
        seen = []

        def spy(self, batch, result=None):
            seen.append(result)
            return engine_emit(self, batch, result)

        module.SchedulerMetricsReporter._emit_forward_pass_metrics = spy
        fsg.apply(ctx_env({}))
        reporter = start_reporter(module)

        reporter._emit_forward_pass_metrics(batch("decode", [3]), result="r")

        self.assertEqual(seen, ["r"])
        self.assertEqual(reporter.scheduler._fpm_publisher.published, ["fpm"])


class Publisher:
    def __init__(self):
        self.published = []

    def publish(self, metrics):
        self.published.append(metrics)


class GuardedReporter:
    """A future engine whose metrics builder copes with a missing mirror."""

    def __init__(self):
        self.scheduler = types.SimpleNamespace(enable_fpm=True, _fpm_publisher=Publisher())

    def _emit_forward_pass_metrics(self, batch, result=None):
        if not self.scheduler.enable_fpm:
            return
        self._build_scheduled_request_metrics(batch)
        self.scheduler._fpm_publisher.publish("fpm")

    def _build_scheduled_request_metrics(self, batch):
        num_decode_requests = 0
        if batch.forward_mode.is_decode() and batch.seq_lens_cpu is not None:
            for sl in batch.seq_lens_cpu:
                num_decode_requests += 1
        return num_decode_requests


class TestNotApplied(unittest.TestCase):
    def test_sglang_missing(self):
        with mock.patch.dict(sys.modules, {MODULE: None}):
            result = fsg.apply(ctx_env({}))
        self.assertFalse(result.applied)
        self.assertIn("sglang", result.note)

    def test_engine_handling_the_missing_mirror_is_left_alone(self):
        module = install_fake_sglang(self)
        module.SchedulerMetricsReporter = GuardedReporter

        result = fsg.apply(ctx_env({}))

        self.assertFalse(result.applied)
        self.assertIn("already", result.note)
        self.assertIs(
            module.SchedulerMetricsReporter.__dict__["_emit_forward_pass_metrics"],
            GuardedReporter._emit_forward_pass_metrics,
        )
        reporter = start_reporter(module)
        reporter._emit_forward_pass_metrics(batch("decode", None))
        self.assertEqual(reporter.scheduler._fpm_publisher.published, ["fpm"])

    def test_apply_is_idempotent(self):
        module = install_fake_sglang(self)
        first = fsg.apply(ctx_env({}))
        patched = module.SchedulerMetricsReporter.__dict__["_emit_forward_pass_metrics"]
        second = fsg.apply(ctx_env({}))
        self.assertTrue(first.applied)
        self.assertTrue(second.applied)
        self.assertIn("already applied", second.note)
        self.assertIs(
            module.SchedulerMetricsReporter.__dict__["_emit_forward_pass_metrics"], patched
        )


if __name__ == "__main__":
    unittest.main()
