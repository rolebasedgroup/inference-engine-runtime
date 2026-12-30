import contextlib
import io
import sys
import types
import unittest
from unittest import mock

from inference_kit import registry, runtime
from inference_kit.features._observability import fpm_cp_gate as fcg

#: Stands in for sglang.srt.managers.scheduler_components.metrics_reporter:
#: the same ``_init_fpm`` gate as upstream (attn_tp_rank == 0 and last pp
#: rank publish on ``<ipc>.<dp_rank>``), with a bind table that refuses a
#: second bind on one endpoint the way ZMQ does.
FAKE_SGLANG = """
class ZMQError(Exception):
    pass


bound = []
get_parallel = lambda: PARALLEL


class _FpmPublisherThread:
    def __init__(self, endpoint, worker_id, dp_rank):
        if endpoint in bound:
            raise ZMQError(f"Address already in use (addr='{endpoint}')")
        bound.append(endpoint)


class SchedulerMetricsReporter:
    def __init__(self):
        import types

        self.scheduler = types.SimpleNamespace()
        self.forward_pass_device_timer = None
        self._init_fpm()

    def _init_fpm(self):
        self.scheduler.enable_fpm = False
        if (
            get_parallel().enable_forward_pass_metrics
            and get_parallel().attn_tp_rank == 0
            and get_parallel().pp_rank == get_parallel().pp_size - 1
        ):
            dp_rank = get_parallel().dp_rank
            dp_rank = dp_rank if dp_rank is not None else 0
            endpoint = f"ipc:///var/run/sglang-fpm/fpm.{dp_rank}"
            self.scheduler._fpm_publisher = _FpmPublisherThread(endpoint, "w", dp_rank)
            self.scheduler.enable_fpm = True
"""

#: Stands in for v0.5.13-v0.5.20 metrics_reporter: no get_parallel, the
#: ranks live on the scheduler's ParallelState (``self.scheduler.ps``) and the
#: FPM switch on server_args.
FAKE_SGLANG_PS = (
    FAKE_SGLANG.replace(
        """get_parallel = lambda: PARALLEL


""",
        "",
    )
    .replace(
        """        self.scheduler = types.SimpleNamespace()
""",
        """        self.scheduler = types.SimpleNamespace(
            ps=PARALLEL,
            server_args=types.SimpleNamespace(enable_forward_pass_metrics=True),
        )
""",
    )
    .replace(
        """            get_parallel().enable_forward_pass_metrics
            and get_parallel().attn_tp_rank == 0
            and get_parallel().pp_rank == get_parallel().pp_size - 1
        ):
            dp_rank = get_parallel().dp_rank
""",
        """            self.scheduler.server_args.enable_forward_pass_metrics
            and self.scheduler.ps.attn_tp_rank == 0
            and self.scheduler.ps.pp_rank == self.scheduler.ps.pp_size - 1
        ):
            dp_rank = self.scheduler.ps.dp_rank
""",
    )
)

PACKAGES = (
    "sglang",
    "sglang.srt",
    "sglang.srt.managers",
    "sglang.srt.managers.scheduler_components",
)
MODULE = PACKAGES[-1] + ".metrics_reporter"


def prefill_cp_rank(cp_rank):
    """tp 4 / attn-cp 4: every CP rank is attn_tp_rank 0 and dp_rank None."""
    return types.SimpleNamespace(
        enable_forward_pass_metrics=True,
        attn_tp_rank=0,
        pp_rank=0,
        pp_size=1,
        dp_rank=None,
        attn_cp_size=4,
        attn_cp_rank=cp_rank,
    )


def plain_tp_rank(tp_rank):
    """tp 2, no DP, no CP."""
    return types.SimpleNamespace(
        enable_forward_pass_metrics=True,
        attn_tp_rank=tp_rank,
        pp_rank=0,
        pp_size=1,
        dp_rank=None,
        attn_cp_size=1,
        attn_cp_rank=0,
    )


def install_fake_sglang(test, source=FAKE_SGLANG):
    module = types.ModuleType(MODULE)
    exec(compile(source, MODULE, "exec"), module.__dict__)
    modules = {name: types.ModuleType(name) for name in PACKAGES}
    modules[MODULE] = module
    patcher = mock.patch.dict(sys.modules, modules)
    patcher.start()
    test.addCleanup(patcher.stop)
    return module


def ctx_env(env):
    return registry.Context(engine="sglang", argv=(), env=env)


def start_reporters(module, parallel_by_process):
    """One SchedulerMetricsReporter per scheduler process, in launch order."""
    states = []
    for parallel in parallel_by_process:
        module.PARALLEL = parallel
        states.append(module.SchedulerMetricsReporter().scheduler)
    return states


class TestAttnCpRanks(unittest.TestCase):
    """The deployment that crashes: every CP rank passes upstream's gate."""

    def setUp(self):
        self.module = install_fake_sglang(self)

    def test_only_cp_rank_0_publishes(self):
        report = runtime.apply_all(
            "sglang", env={"IK_WRAPPED": "1", "IK_OBSERVABILITY": "1", "IK_FPM": "1"}
        )
        outcome = next(o for o in report.outcomes if o.feature.name == "observability")
        self.assertTrue(outcome.applied, outcome.note)
        self.assertIn("fpm_cp_gate", outcome.note)

        schedulers = start_reporters(self.module, [prefill_cp_rank(cp) for cp in range(4)])

        self.assertEqual([s.enable_fpm for s in schedulers], [True, False, False, False])
        self.assertEqual(self.module.bound, ["ipc:///var/run/sglang-fpm/fpm.0"])
        self.assertFalse(hasattr(schedulers[1], "_fpm_publisher"))

    def test_note_names_the_gate(self):
        result = fcg.apply(ctx_env({}))
        self.assertTrue(result.applied)
        self.assertIn("attn_cp_rank", result.note)


class TestWithoutAttnCp(unittest.TestCase):
    def setUp(self):
        self.module = install_fake_sglang(self)

    def test_upstream_gate_is_untouched(self):
        fcg.apply(ctx_env({}))

        schedulers = start_reporters(self.module, [plain_tp_rank(0), plain_tp_rank(1)])

        self.assertEqual([s.enable_fpm for s in schedulers], [True, False])

    def test_fpm_disabled_leaves_every_scheduler_off(self):
        fcg.apply(ctx_env({}))
        rank0 = plain_tp_rank(0)
        rank0.enable_forward_pass_metrics = False

        schedulers = start_reporters(self.module, [rank0, prefill_cp_rank(2)])

        self.assertEqual([s.enable_fpm for s in schedulers], [False, False])
        self.assertEqual(self.module.bound, [])


class TestNotApplied(unittest.TestCase):
    def test_sglang_missing(self):
        with mock.patch.dict(sys.modules, {MODULE: None}):
            result = fcg.apply(ctx_env({}))
        self.assertFalse(result.applied)
        self.assertIn("sglang", result.note)

    def test_engine_already_gating_on_cp_rank_is_left_alone(self):
        module = install_fake_sglang(self)
        module.SchedulerMetricsReporter = AlreadyGatedReporter

        result = fcg.apply(ctx_env({}))

        self.assertFalse(result.applied)
        self.assertIn("already", result.note)
        self.assertIs(
            module.SchedulerMetricsReporter.__dict__["_init_fpm"],
            AlreadyGatedReporter._init_fpm,
        )

    def test_apply_is_idempotent(self):
        module = install_fake_sglang(self)
        first = fcg.apply(ctx_env({}))
        patched = module.SchedulerMetricsReporter.__dict__["_init_fpm"]
        second = fcg.apply(ctx_env({}))
        self.assertTrue(first.applied)
        self.assertTrue(second.applied)
        self.assertIn("already applied", second.note)
        self.assertIs(module.SchedulerMetricsReporter.__dict__["_init_fpm"], patched)


class AlreadyGatedReporter:
    """A future engine whose own gate excludes non-zero attention-CP ranks."""

    def _init_fpm(self):
        self.scheduler.enable_fpm = False
        if get_parallel().attn_tp_rank == 0 and get_parallel().attn_cp_rank == 0:  # noqa: F821
            self.scheduler.enable_fpm = True


class TestSchedulerParallelState(unittest.TestCase):
    """v0.5.13-v0.5.20: no get_parallel, ranks on ``self.scheduler.ps``."""

    def setUp(self):
        self.module = install_fake_sglang(self, FAKE_SGLANG_PS)

    def test_only_cp_rank_0_publishes(self):
        result = fcg.apply(ctx_env({}))
        self.assertTrue(result.applied)

        schedulers = start_reporters(self.module, [prefill_cp_rank(cp) for cp in range(4)])

        self.assertEqual([s.enable_fpm for s in schedulers], [True, False, False, False])
        self.assertEqual(self.module.bound, ["ipc:///var/run/sglang-fpm/fpm.0"])

    def test_plain_tp_ranks_keep_the_upstream_gate(self):
        fcg.apply(ctx_env({}))

        schedulers = start_reporters(self.module, [plain_tp_rank(0), plain_tp_rank(1)])

        self.assertEqual([s.enable_fpm for s in schedulers], [True, False])


class TestUnknownRankLayout(unittest.TestCase):
    def test_passes_through_to_the_engine_and_says_so(self):
        module = install_fake_sglang(self, FAKE_SGLANG_PS)
        fcg.apply(ctx_env({}))
        # A layout neither supported accessor describes: ps without CP fields.
        module.PARALLEL = types.SimpleNamespace(attn_tp_rank=0, pp_rank=0, pp_size=1, dp_rank=None)
        stderr = io.StringIO()

        with contextlib.redirect_stderr(stderr):
            module.SchedulerMetricsReporter().scheduler

        # Upstream behaviour, i.e. still the crash on a real second bind.
        self.assertEqual(module.bound, ["ipc:///var/run/sglang-fpm/fpm.0"])
        self.assertIn("fpm_cp_gate", stderr.getvalue())
        self.assertIn("attn_cp_rank", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
