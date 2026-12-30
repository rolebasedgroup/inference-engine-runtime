import unittest
from unittest import mock

from inference_kit import deps, registry, runtime
from inference_kit.features import observability as obs
from inference_kit.features import python_pipe_size
from inference_kit.features._observability import signals
from inference_kit.registry import ConfigError, Context, SkipFeature

ENDPOINT = "http://otel-collector.observability:4317"
OTEL_ENDPOINT = "http://otel-collector.observability:4317"
DEFAULT_IPC = "ipc:///var/run/sglang-fpm/fpm"
DEFAULT_KV_CONFIG = '{"publisher":"zmq","endpoint":"tcp://*:5557"}'
POD = "sglang-d-agg-engine-0"
ARGV = ("python3", "-m", "sglang.launch_server")

TRACE_ENV = {
    "SGLANG_TRACE_LEVEL": "2",
    "SGLANG_DIAG_BYPASS_HEALTH_GENERATE": "true",
    "SGLANG_TRACE_ASYNC": "1",
}


def context(argv=ARGV, **env):
    return Context(engine="sglang", argv=tuple(argv), env=env)


def probe_installed(*absent):
    """Patch the dependency probe: every package a signal declares resolves,
    except the import names in ``absent``."""
    names = {name for requires in signals.SIGNAL_REQUIRES.values() for name in requires}
    return mock.patch.object(
        deps,
        "locate",
        side_effect=lambda name: object() if name in names - set(absent) else None,
    )


class TestSignalFlags(unittest.TestCase):
    """The exec half's building blocks, one per signal."""

    def test_trace_injects_flags_endpoint_and_env_defaults(self):
        injection = signals.trace_plan(context(IK_TRACE_OTLP_ENDPOINT=ENDPOINT))
        self.assertEqual(injection.argv, ("--enable-trace", "--otlp-traces-endpoint", ENDPOINT))
        self.assertEqual(dict(injection.env), TRACE_ENV)
        self.assertIn(ENDPOINT, injection.note)

    def test_trace_endpoint_falls_back_to_the_otel_exporter_variable(self):
        injection = signals.trace_plan(context(OTEL_EXPORTER_OTLP_ENDPOINT=OTEL_ENDPOINT))
        self.assertEqual(injection.argv[-1], OTEL_ENDPOINT)

    def test_trace_explicit_endpoint_beats_the_fallback(self):
        injection = signals.trace_plan(
            context(
                IK_TRACE_OTLP_ENDPOINT=ENDPOINT, OTEL_EXPORTER_OTLP_ENDPOINT="http://other:4317"
            )
        )
        self.assertEqual(injection.argv[-1], ENDPOINT)

    def test_trace_level_and_async_are_configurable(self):
        injection = signals.trace_plan(
            context(IK_TRACE_OTLP_ENDPOINT=ENDPOINT, IK_TRACE_LEVEL="1", IK_TRACE_ASYNC="0")
        )
        self.assertEqual(injection.env["SGLANG_TRACE_LEVEL"], "1")
        self.assertNotIn("SGLANG_TRACE_ASYNC", injection.env)

    def test_trace_skips_without_endpoint(self):
        # No default address: guessing one would send traces into the void
        # while the Summary claimed tracing was configured.
        with self.assertRaises(SkipFeature) as caught:
            signals.trace_plan(context())
        self.assertIn("IK_TRACE_OTLP_ENDPOINT", str(caught.exception))
        self.assertIn("OTEL_EXPORTER_OTLP_ENDPOINT", str(caught.exception))

    def test_trace_skips_when_user_set_enable_trace(self):
        ctx = context(argv=ARGV + ("--enable-trace",), IK_TRACE_OTLP_ENDPOINT=ENDPOINT)
        with self.assertRaises(SkipFeature) as caught:
            signals.trace_plan(ctx)
        self.assertIn("--enable-trace", str(caught.exception))

    def test_fpm_injects_three_flags_with_pod_worker_id(self):
        injection = signals.fpm_plan(context(RBG_ROLE_INSTANCE_NAME=POD))
        self.assertEqual(
            injection.argv,
            (
                "--enable-forward-pass-metrics",
                "--forward-pass-metrics-ipc-name",
                DEFAULT_IPC,
                "--forward-pass-metrics-worker-id",
                POD,
            ),
        )
        self.assertEqual(injection.warnings, ())

    def test_fpm_ipc_name_is_configurable(self):
        injection = signals.fpm_plan(
            context(RBG_ROLE_INSTANCE_NAME=POD, IK_FPM_IPC_NAME="ipc:///tmp/fpm")
        )
        self.assertIn("ipc:///tmp/fpm", injection.argv)
        self.assertNotIn(DEFAULT_IPC, injection.argv)

    def test_fpm_worker_id_falls_back_to_hostname_with_warning(self):
        # kubelet expands $(VAR) only in authored args; CLI-injected argv gets
        # no expansion, so the feature must resolve the pod name itself.
        with mock.patch.object(signals.socket, "gethostname", return_value="fallback-host"):
            injection = signals.fpm_plan(context())
        self.assertEqual(injection.argv[-1], "fallback-host")
        self.assertTrue(any("RBG_ROLE_INSTANCE_NAME" in w for w in injection.warnings))

    def test_fpm_skips_when_user_set_enable_fpm(self):
        ctx = context(argv=ARGV + ("--enable-forward-pass-metrics",))
        with self.assertRaises(SkipFeature) as caught:
            signals.fpm_plan(ctx)
        self.assertIn("--enable-forward-pass-metrics", str(caught.exception))

    def test_kv_events_injects_default_config_verbatim(self):
        injection = signals.kv_events_plan(context())
        self.assertEqual(injection.argv, ("--kv-events-config", DEFAULT_KV_CONFIG))

    def test_kv_events_config_is_configurable(self):
        custom = '{"publisher":"zmq","endpoint":"tcp://*:6000"}'
        injection = signals.kv_events_plan(context(IK_KV_EVENTS_CONFIG=custom))
        self.assertEqual(injection.argv, ("--kv-events-config", custom))

    def test_kv_events_invalid_json_is_refused(self):
        # The engine would crash on a malformed config; refusing before exec
        # beats a CrashLoop with the reason buried in engine logs.
        with self.assertRaises(ConfigError) as caught:
            signals.kv_events_plan(context(IK_KV_EVENTS_CONFIG="{not json"))
        self.assertIn("IK_KV_EVENTS_CONFIG", str(caught.exception))

    def test_kv_events_non_object_json_is_refused(self):
        with self.assertRaises(ConfigError):
            signals.kv_events_plan(context(IK_KV_EVENTS_CONFIG="[]"))

    def test_kv_events_skips_when_user_set_kv_events_config(self):
        ctx = context(argv=ARGV + ("--kv-events-config", "{}"))
        with self.assertRaises(SkipFeature) as caught:
            signals.kv_events_plan(ctx)
        self.assertIn("--kv-events-config", str(caught.exception))

    def test_metrics_injects_enable_metrics(self):
        injection = signals.metrics_plan(context())
        self.assertEqual(injection.argv, ("--enable-metrics",))
        self.assertEqual(dict(injection.env), {})

    def test_metrics_skips_when_user_set_enable_metrics(self):
        ctx = context(argv=ARGV + ("--enable-metrics",))
        with self.assertRaises(SkipFeature) as caught:
            signals.metrics_plan(ctx)
        self.assertIn("--enable-metrics", str(caught.exception))


class TestFeatureMetadata(unittest.TestCase):
    def test_declared_shape(self):
        feature = obs.FEATURE
        self.assertEqual(feature.name, "observability")
        self.assertEqual(feature.level, 2)
        self.assertEqual(feature.engines, frozenset({"sglang"}))
        self.assertEqual(feature.switch, "IK_OBSERVABILITY")
        # Both halves: launch flags at exec time, hooks inside the engine.
        self.assertIsNotNone(feature.plan)
        self.assertIsNotNone(feature.apply)

    def test_params_target_ik_vars(self):
        self.assertEqual(
            dict(obs.FEATURE.params),
            {
                "trace": "IK_TRACE",
                "fpm": "IK_FPM",
                "kv-events": "IK_KV_EVENTS",
                "metrics": "IK_METRICS",
                "otlp-endpoint": "IK_TRACE_OTLP_ENDPOINT",
                "trace-level": "IK_TRACE_LEVEL",
                "trace-async": "IK_TRACE_ASYNC",
                "sampler-ratio": "IK_TRACE_SAMPLER_ARG",
                "keep-internal": "IK_TRACE_REQUIRE_HEADER_KEEP_INTERNAL",
                "fastapi-telemetry": "IK_FASTAPI_TELEMETRY",
                "fpm-ipc-name": "IK_FPM_IPC_NAME",
                "kv-events-config": "IK_KV_EVENTS_CONFIG",
            },
        )

    def test_no_feature_level_requires(self):
        # A union here would skip the whole feature when one signal's package
        # is missing; each signal is probed inside plan() instead.
        self.assertEqual(dict(obs.FEATURE.requires), {})

    def test_signal_requires_mirror_what_sglang_imports(self):
        self.assertEqual(
            signals.SIGNAL_REQUIRES["trace"],
            {
                "opentelemetry": "sglang[tracing]",
                "opentelemetry.sdk.trace": "sglang[tracing]",
                "opentelemetry.exporter.otlp.proto.grpc.trace_exporter": "sglang[tracing]",
                "opentelemetry.exporter.otlp.proto.http.trace_exporter": "sglang[tracing]",
            },
        )
        self.assertEqual(
            signals.SIGNAL_REQUIRES["metrics"], {"prometheus_client": "prometheus-client"}
        )
        self.assertEqual(signals.SIGNAL_REQUIRES["fpm"], {"zmq": "pyzmq"})
        self.assertEqual(signals.SIGNAL_REQUIRES["kv_events"], {"zmq": "pyzmq"})


class TestSignalSwitches(unittest.TestCase):
    def test_only_metrics_defaults_on(self):
        self.assertEqual(obs.enabled_signals({}), ("metrics",))

    def test_explicit_switches_win_in_signal_order(self):
        env = {"IK_METRICS": "0", "IK_KV_EVENTS": "1", "IK_TRACE": "true", "IK_FPM": "on"}
        self.assertEqual(obs.enabled_signals(env), ("trace", "fpm", "kv_events"))

    def test_unparseable_value_means_the_default(self):
        self.assertEqual(
            obs.enabled_signals({"IK_TRACE": "maybe", "IK_METRICS": "2"}), ("metrics",)
        )
        self.assertEqual(obs.enabled_signals({"IK_FPM": "maybe", "IK_METRICS": "0"}), ())
        self.assertEqual(obs.enabled_signals({"IK_METRICS": "maybe"}), ("metrics",))


class TestGating(unittest.TestCase):
    def decide(self, level, env, engine="sglang"):
        return registry.decide(obs.FEATURE, engine, level, env)

    def test_level_2_not_reached_by_level_1(self):
        self.assertFalse(self.decide(1, {"IK_TRACE": "1"}).enabled)

    def test_level_2_reached_by_level_2(self):
        self.assertTrue(self.decide(2, {}).enabled)

    def test_switch_forces_on(self):
        self.assertTrue(self.decide(0, {"IK_OBSERVABILITY": "1"}).enabled)

    def test_switch_off_wins(self):
        decision = self.decide(3, {"IK_OBSERVABILITY": "0", "IK_TRACE": "1"})
        self.assertFalse(decision.enabled)

    def test_signal_switches_do_not_bypass_the_feature_gate(self):
        # IK_TRACE is a parameter of the feature, not a switch of its own.
        self.assertFalse(self.decide(0, {"IK_TRACE": "1", "IK_FPM": "1"}).enabled)

    def test_other_engines_unsupported(self):
        decision = self.decide(3, {"IK_OBSERVABILITY": "1"}, engine="vllm")
        self.assertFalse(decision.enabled)
        self.assertIn("unsupported", decision.reason)


class TestRequires(unittest.TestCase):
    """A signal whose packages the image lacks must not inject its flag — and
    must not take the other signals down with it."""

    ENV = {
        "IK_OBSERVABILITY": "1",
        "IK_TRACE": "1",
        "IK_TRACE_OTLP_ENDPOINT": ENDPOINT,
        "IK_FPM": "1",
        "IK_KV_EVENTS": "1",
        "IK_METRICS": "1",
        "RBG_ROLE_INSTANCE_NAME": POD,
    }

    def plan(self, absent, argv=ARGV, env=None):
        with probe_installed(*absent):
            return registry.plan((obs.FEATURE,), "sglang", argv, env or self.ENV)

    def test_missing_otel_skips_trace_and_leaves_the_others(self):
        plan = self.plan(absent={"opentelemetry.sdk.trace"})
        self.assertNotIn("--enable-trace", plan.argv_extra)
        self.assertNotIn("SGLANG_TRACE_LEVEL", plan.env)
        self.assertIn("--enable-metrics", plan.argv_extra)
        self.assertIn("--enable-forward-pass-metrics", plan.argv_extra)
        decision = plan.decisions[0]
        self.assertTrue(decision.enabled)
        self.assertIn("not injected: trace", decision.injection.note)
        self.assertTrue(
            any(
                "trace signal skipped — " in w and "pip install 'sglang[tracing]'" in w
                for w in plan.warnings
            )
        )

    def test_missing_prometheus_client_skips_metrics_only(self):
        plan = self.plan(absent={"prometheus_client"})
        self.assertNotIn("--enable-metrics", plan.argv_extra)
        self.assertIn("--enable-trace", plan.argv_extra)
        self.assertTrue(any("pip install prometheus-client" in w for w in plan.warnings))

    def test_missing_zmq_skips_fpm_and_kv_events(self):
        plan = self.plan(absent={"zmq"})
        self.assertNotIn("--enable-forward-pass-metrics", plan.argv_extra)
        self.assertNotIn("--kv-events-config", plan.argv_extra)
        self.assertIn("--enable-metrics", plan.argv_extra)
        self.assertTrue(any("pip install pyzmq" in w for w in plan.warnings))

    def test_user_authored_enable_trace_still_reports_the_missing_package(self):
        # The flag is the user's, so the engine will still hit the missing
        # import — the Summary owes them the reason.
        plan = self.plan(absent={"opentelemetry.sdk.trace"}, argv=ARGV + ("--enable-trace",))
        self.assertTrue(any("sglang[tracing]" in w for w in plan.warnings))


class TestPlan(unittest.TestCase):
    def setUp(self):
        # Runs the real signals through the dependency gate; keep the tests
        # independent of what the test machine happens to have installed.
        patcher = probe_installed()
        patcher.start()
        self.addCleanup(patcher.stop)

    def plan(self, argv=ARGV, **env):
        return registry.plan((obs.FEATURE,), "sglang", argv, env)

    def test_all_four_inject_in_signal_order(self):
        plan = self.plan(
            IK_OBSERVABILITY="1",
            IK_TRACE="1",
            IK_TRACE_OTLP_ENDPOINT=ENDPOINT,
            IK_FPM="1",
            IK_KV_EVENTS="1",
            IK_METRICS="1",
            RBG_ROLE_INSTANCE_NAME=POD,
        )
        self.assertEqual(
            plan.argv_extra,
            (
                "--enable-trace",
                "--otlp-traces-endpoint",
                ENDPOINT,
                "--enable-forward-pass-metrics",
                "--forward-pass-metrics-ipc-name",
                DEFAULT_IPC,
                "--forward-pass-metrics-worker-id",
                POD,
                "--kv-events-config",
                DEFAULT_KV_CONFIG,
                "--enable-metrics",
            ),
        )
        self.assertEqual(dict(plan.env), TRACE_ENV)
        self.assertEqual(plan.warnings, ())

    def test_default_signal_set_is_metrics_only(self):
        plan = self.plan(IK_OBSERVABILITY="1")
        self.assertEqual(plan.argv_extra, ("--enable-metrics",))
        self.assertEqual(dict(plan.env), {})

    def test_user_env_wins_over_trace_injection(self):
        plan = self.plan(
            IK_OBSERVABILITY="1",
            IK_TRACE="1",
            IK_TRACE_OTLP_ENDPOINT=ENDPOINT,
            SGLANG_TRACE_LEVEL="1",
        )
        self.assertNotIn("SGLANG_TRACE_LEVEL", plan.env)
        self.assertTrue(any("SGLANG_TRACE_LEVEL" in w for w in plan.warnings))

    def test_authored_flags_skip_without_blocking_other_signals(self):
        # Migration safety: a role that still carries one authored flag keeps
        # it (skipped with a reason) while the other signals inject normally.
        plan = self.plan(
            argv=ARGV + ("--enable-metrics",),
            IK_OBSERVABILITY="1",
            IK_TRACE="1",
            IK_TRACE_OTLP_ENDPOINT=ENDPOINT,
            IK_METRICS="1",
        )
        self.assertNotIn("--enable-metrics", plan.argv_extra)
        self.assertIn("--enable-trace", plan.argv_extra)
        self.assertTrue(any("metrics signal skipped — " in w for w in plan.warnings))

    def test_all_signals_off_skips_the_feature(self):
        plan = self.plan(IK_OBSERVABILITY="1", IK_METRICS="0")
        decision = plan.decisions[0]
        self.assertFalse(decision.enabled)
        self.assertIn("all signals are off", decision.reason)
        self.assertTrue(any(w.startswith("observability: skipped — ") for w in plan.warnings))

    def test_bad_kv_events_config_refuses_the_launch(self):
        with self.assertRaises(ConfigError):
            self.plan(IK_OBSERVABILITY="1", IK_KV_EVENTS="1", IK_KV_EVENTS_CONFIG="{bad")

    def test_everything_authored_is_still_not_a_silent_noop(self):
        plan = self.plan(argv=ARGV + ("--enable-metrics",), IK_OBSERVABILITY="1")
        self.assertEqual(plan.argv_extra, ())
        self.assertIn("no launch flag to inject", plan.decisions[0].injection.note)
        self.assertTrue(plan.warnings)


class TestApply(unittest.TestCase):
    """The in-process half orchestrates one applier per hook family; each
    family's own behaviour is covered by its module tests."""

    def setUp(self):
        self.calls = []
        appliers = {
            signal: tuple(self._recording(a.__module__.rsplit(".", 1)[-1]) for a in modules)
            for signal, modules in obs._APPLIERS.items()
        }
        patcher = mock.patch.dict(obs._APPLIERS, appliers)
        patcher.start()
        self.addCleanup(patcher.stop)
        for module in (obs.fastapi_disable, obs.fastapi_require_header):
            patcher = mock.patch.object(
                module, "apply", self._recording(module.__name__.rsplit(".", 1)[-1])
            )
            patcher.start()
            self.addCleanup(patcher.stop)

    def _recording(self, label):
        def apply(ctx):
            self.calls.append(label)
            return registry.ApplyResult(
                applied=True, note=f"{label} done", warnings=(f"{label} w",)
            )

        return apply

    def enabled(self, **env):
        env.setdefault("IK_OBSERVABILITY", "1")
        return obs.apply(context(**env))

    def test_trace_signal_runs_every_trace_applier_and_disables_fastapi_telemetry(self):
        result = self.enabled(IK_TRACE="1")
        self.assertTrue(result.applied)
        self.assertEqual(
            self.calls,
            [
                "span_semconv",
                "trace_sampler",
                "trace_require_header",
                "first_token",
                "request_id",
                "request_end_log",
                "fastapi_disable",
            ],
        )
        self.assertIn("— span_semconv done", result.note)
        self.assertIn("— request_end_log done", result.note)
        self.assertIn("span_semconv done", result.note)
        self.assertTrue(any(w.endswith(": span_semconv w") for w in result.warnings))

    def test_fastapi_telemetry_header_mode_swaps_the_applier(self):
        self.enabled(IK_TRACE="1", IK_FASTAPI_TELEMETRY="header")
        self.assertIn("fastapi_require_header", self.calls)
        self.assertNotIn("fastapi_disable", self.calls)

    def test_fastapi_telemetry_is_untouched_without_trace(self):
        self.calls.clear()
        self.enabled(IK_FPM="1")
        self.assertNotIn("fastapi_disable", self.calls)
        self.assertNotIn("fastapi_require_header", self.calls)

    def test_unknown_fastapi_telemetry_value_is_not_applied(self):
        result = self.enabled(IK_TRACE="1", IK_FASTAPI_TELEMETRY="everything")
        self.assertTrue(result.applied)
        self.assertTrue(
            any("IK_FASTAPI_TELEMETRY" in w and "not applied" in w for w in result.warnings)
        )

    def test_fpm_signal_runs_only_the_fpm_appliers(self):
        self.enabled(IK_FPM="1", IK_METRICS="0")
        self.assertEqual(self.calls, ["fpm_cp_gate", "fpm_seq_lens_guard"])

    def test_default_signal_set_has_no_in_process_half(self):
        result = self.enabled()
        self.assertFalse(result.applied)
        self.assertEqual(self.calls, [])

    def test_signal_off_skips_its_appliers(self):
        self.enabled(IK_TRACE="0")
        self.assertNotIn("trace_sampler", self.calls)

    def test_one_failing_applier_does_not_hide_the_others(self):
        trace = list(obs._APPLIERS["trace"])
        trace[0] = lambda ctx: registry.ApplyResult(applied=False, note="sglang version lacks it")
        with mock.patch.dict(obs._APPLIERS, {"trace": tuple(trace)}):
            result = self.enabled(IK_TRACE="1", IK_METRICS="0")
        self.assertTrue(result.applied)
        self.assertTrue(any("sglang version lacks it — not applied" in w for w in result.warnings))

    def test_one_raising_applier_does_not_stop_the_others(self):
        trace = list(obs._APPLIERS["trace"])

        def raising(ctx):
            raise RuntimeError("hook bug")

        trace[0] = raising
        with mock.patch.dict(obs._APPLIERS, {"trace": tuple(trace)}):
            result = self.enabled(IK_TRACE="1", IK_METRICS="0")
        self.assertTrue(result.applied)
        self.assertIn("trace_sampler", self.calls)
        self.assertTrue(
            any(
                "apply() raised RuntimeError: hook bug" in w and w.endswith("not applied")
                for w in result.warnings
            )
        )


class TestRuntimeGates(unittest.TestCase):
    """The merged feature through runtime.apply_all, against a fake sglang."""

    def setUp(self):
        # apply_all also runs the level-1 python_pipe_size, whose probe
        # succeeds for real on Linux and would wrap Popen._launch for the
        # rest of the process (test_python_pipe_size expects it untouched).
        patcher = mock.patch.object(python_pipe_size, "_probe", return_value=(None, "isolated"))
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_unwrapped_does_not_patch(self):
        from tests.test_fpm_seq_lens_guard import install_fake_sglang

        module = install_fake_sglang(self)
        original = module.SchedulerMetricsReporter.__dict__["_emit_forward_pass_metrics"]
        report = runtime.apply_all("sglang", env={"IK_OBSERVABILITY": "1", "IK_FPM": "1"})
        self.assertIs(
            module.SchedulerMetricsReporter.__dict__["_emit_forward_pass_metrics"], original
        )
        outcome = next(o for o in report.outcomes if o.feature.name == "observability")
        self.assertFalse(outcome.applied)
        self.assertIn("IK_WRAPPED", outcome.reason)

    def test_wrapped_with_fpm_signal_patches_through_the_plugin(self):
        from tests.test_fpm_seq_lens_guard import install_fake_sglang

        install_fake_sglang(self)
        report = runtime.apply_all(
            "sglang", env={"IK_WRAPPED": "1", "IK_OBSERVABILITY": "1", "IK_FPM": "1"}
        )
        outcome = next(o for o in report.outcomes if o.feature.name == "observability")
        self.assertTrue(outcome.applied)
        self.assertIn("fpm_seq_lens_guard", outcome.note)
        self.assertNotIn("trace_sampler", outcome.note)

    def test_wrapped_without_the_feature_leaves_the_engine_alone(self):
        from tests.test_fpm_seq_lens_guard import install_fake_sglang

        module = install_fake_sglang(self)
        original = module.SchedulerMetricsReporter.__dict__["_emit_forward_pass_metrics"]
        report = runtime.apply_all("sglang", env={"IK_WRAPPED": "1", "IK_ALL": "2"})
        self.assertIs(
            module.SchedulerMetricsReporter.__dict__["_emit_forward_pass_metrics"], original
        )
        outcome = next(o for o in report.outcomes if o.feature.name == "observability")
        # Enabled by the level, but the default signal set (metrics) has no
        # in-process half — reported, not hidden.
        self.assertFalse(outcome.applied)
        self.assertFalse(outcome.forced)

    def test_trace_signal_patches_first_token_through_the_plugin(self):
        from tests.test_first_token import Scaffold as FirstTokenScaffold

        scaffold = FirstTokenScaffold()
        scaffold.setUp()
        try:
            report = runtime.apply_all(
                "sglang", env={"IK_WRAPPED": "1", "IK_OBSERVABILITY": "1", "IK_TRACE": "1"}
            )
        finally:
            scaffold.doCleanups()
        outcome = next(o for o in report.outcomes if o.feature.name == "observability")
        self.assertTrue(outcome.applied)
        self.assertIn("first_token", outcome.note)


if __name__ == "__main__":
    unittest.main()
