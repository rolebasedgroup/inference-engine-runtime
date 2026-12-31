import os
import tempfile
import unittest
from unittest import mock

from inference_kit import config_file, deps, registry, runtime


def apply_feature(name="pf", level=1, engines=("sglang",), apply=None, requires=None):
    return registry.Feature(
        name=name,
        level=level,
        engines=frozenset(engines),
        apply=apply
        if apply is not None
        else (lambda ctx: registry.ApplyResult(applied=True, note="ok")),
        requires=requires or {},
    )


class TestApplyAll(unittest.TestCase):
    def test_applies_enabled_feature_and_passes_context(self):
        seen = []

        def apply(ctx):
            seen.append(ctx)
            return registry.ApplyResult(applied=True, note="pipes enlarged")

        feature = apply_feature(apply=apply)
        with mock.patch.object(registry, "registered", return_value=(feature,)):
            report = runtime.apply_all("sglang", {"IK_ALL": "1", "IK_WRAPPED": "1"})

        self.assertEqual(len(report.outcomes), 1)
        outcome = report.outcomes[0]
        self.assertTrue(outcome.enabled)
        self.assertTrue(outcome.applied)
        self.assertEqual(outcome.note, "pipes enlarged")
        self.assertEqual(seen[0].engine, "sglang")
        self.assertEqual(seen[0].env, {"IK_ALL": "1", "IK_WRAPPED": "1"})

    def test_switch_off_means_apply_never_runs(self):
        calls = []

        def apply(ctx):
            calls.append(ctx)
            return registry.ApplyResult(applied=True)

        feature = apply_feature(apply=apply)
        with mock.patch.object(registry, "registered", return_value=(feature,)):
            report = runtime.apply_all("sglang", {"IK_ALL": "3", "IK_PF": "0", "IK_WRAPPED": "1"})

        self.assertEqual(calls, [])
        self.assertFalse(report.outcomes[0].enabled)

    def test_apply_exception_is_recorded_not_raised(self):
        def boom(ctx):
            raise RuntimeError("kaboom")

        feature = apply_feature(apply=boom)
        with mock.patch.object(registry, "registered", return_value=(feature,)):
            report = runtime.apply_all("sglang", {"IK_ALL": "1", "IK_WRAPPED": "1"})

        outcome = report.outcomes[0]
        self.assertTrue(outcome.enabled)
        self.assertFalse(outcome.applied)
        self.assertIn("RuntimeError", outcome.note)
        self.assertIn("kaboom", outcome.note)

    def test_exec_only_features_are_ignored(self):
        exec_feature = registry.Feature(
            name="mx",
            level=1,
            engines=frozenset({"sglang"}),
            plan=lambda ctx: registry.Injection(),
        )
        with mock.patch.object(registry, "registered", return_value=(exec_feature,)):
            report = runtime.apply_all("sglang", {"IK_ALL": "1", "IK_WRAPPED": "1"})

        self.assertEqual(report.outcomes, ())


class TestRequires(unittest.TestCase):
    ENV = {"IK_ALL": "1", "IK_WRAPPED": "1"}

    def apply_one(self, feature, present, env=None):
        patcher = mock.patch.object(
            deps,
            "locate",
            side_effect=lambda name: object() if name in present else None,
        )
        with (
            patcher,
            mock.patch.object(registry, "registered", return_value=(feature,)),
        ):
            return runtime.apply_all("sglang", self.ENV if env is None else env)

    def test_missing_dependency_is_not_applied_and_apply_never_runs(self):
        calls = []

        def apply(ctx):
            calls.append(ctx)
            return registry.ApplyResult(applied=True)

        report = self.apply_one(
            apply_feature(apply=apply, requires={"demo.pkg": "demo-pkg"}), present=set()
        )

        outcome = report.outcomes[0]
        self.assertTrue(outcome.enabled)
        self.assertFalse(outcome.applied)
        self.assertEqual(
            outcome.note,
            "demo-pkg not installed (demo.pkg); pip install demo-pkg",
        )
        self.assertEqual(calls, [])

    def test_present_dependency_lets_apply_run(self):
        report = self.apply_one(
            apply_feature(requires={"demo.pkg": "demo-pkg"}), present={"demo.pkg"}
        )

        self.assertTrue(report.outcomes[0].applied)

    def test_forced_switch_does_not_bypass_the_probe(self):
        calls = []

        def apply(ctx):
            calls.append(ctx)
            return registry.ApplyResult(applied=True)

        report = self.apply_one(
            apply_feature(apply=apply, requires={"demo.pkg": "demo-pkg"}),
            present=set(),
            env={"IK_PF": "1", "IK_WRAPPED": "1"},
        )

        outcome = report.outcomes[0]
        self.assertTrue(outcome.forced)
        self.assertFalse(outcome.applied)
        self.assertEqual(calls, [])

    def test_level_gate_skips_before_the_probe(self):
        with mock.patch.object(deps, "locate") as probe:
            report = self.apply_one(
                apply_feature(requires={"demo.pkg": "demo-pkg"}),
                present=set(),
                env={"IK_WRAPPED": "1"},
            )
        probe.assert_not_called()
        self.assertFalse(report.outcomes[0].enabled)

    def test_feature_without_requires_never_probes(self):
        with mock.patch.object(deps, "locate") as probe:
            report = self.apply_one(apply_feature(), present=set())
        probe.assert_not_called()
        self.assertTrue(report.outcomes[0].applied)

    def test_renders_as_a_not_applied_line(self):
        report = self.apply_one(apply_feature(requires={"demo.pkg": "demo-pkg"}), present=set())

        self.assertEqual(
            runtime.render(report),
            "[inference-kit] pf: NOT applied — demo-pkg not installed (demo.pkg); "
            "pip install demo-pkg\n",
        )


class TestWrapperGate(unittest.TestCase):
    def test_unwrapped_disables_every_apply_feature(self):
        calls = []

        def apply(ctx):
            calls.append(ctx)
            return registry.ApplyResult(applied=True)

        feature = apply_feature(name="pf", apply=apply)
        with mock.patch.object(registry, "registered", return_value=(feature,)):
            report = runtime.apply_all("sglang", {"IK_ALL": "1"})

        self.assertEqual(calls, [])
        outcome = report.outcomes[0]
        self.assertFalse(outcome.enabled)
        self.assertFalse(outcome.applied)
        self.assertIn("inferencekit wrapper", outcome.reason)

    def test_forced_switch_does_not_bypass_the_wrapper_gate(self):
        feature = apply_feature()
        with mock.patch.object(registry, "registered", return_value=(feature,)):
            report = runtime.apply_all("sglang", {"IK_PF": "1"})

        self.assertFalse(report.outcomes[0].enabled)

    def test_report_records_the_marker_state(self):
        feature = apply_feature()
        with mock.patch.object(registry, "registered", return_value=(feature,)):
            unwrapped = runtime.apply_all("sglang", {"IK_ALL": "1"})
            wrapped = runtime.apply_all("sglang", {"IK_ALL": "1", "IK_WRAPPED": "1"})

        self.assertFalse(unwrapped.wrapped)
        self.assertTrue(wrapped.wrapped)

    def test_unwrapped_with_intent_prints_one_gate_line(self):
        feature = apply_feature(name="pf")
        with mock.patch.object(registry, "registered", return_value=(feature,)):
            report = runtime.apply_all("sglang", {"IK_ALL": "1"})

        # One line total, not one per feature: every feature is off for the
        # same reason, and naming the fix once is what debuggability needs.
        self.assertEqual(
            runtime.render(report),
            "[inference-kit] disabled — launch via 'inferencekit <engine "
            "command...>' to enable features (IK_WRAPPED not set)\n",
        )

    def test_unwrapped_forced_switch_prints_the_gate_line(self):
        feature = apply_feature(name="pf")
        with mock.patch.object(registry, "registered", return_value=(feature,)):
            report = runtime.apply_all("sglang", {"IK_PF": "1"})

        self.assertIn("inferencekit <engine command...>", runtime.render(report))

    def test_unwrapped_without_intent_prints_nothing(self):
        feature = apply_feature(name="pf")
        with mock.patch.object(registry, "registered", return_value=(feature,)):
            report = runtime.apply_all("sglang", {"IK_ALL": "0"})

        self.assertEqual(runtime.render(report), "")


class TestScenarioApply(unittest.TestCase):
    """IK_SCENARIO drives the same gate chain the exec half uses."""

    def setUp(self):
        # Registered by name so the scenario's member list is complete
        # (resolve checks _REGISTRY); the apply loop still runs the mock
        # feature below via the registered() patch.
        registry.register(
            "pf", level=1, engines=("sglang",), apply=lambda ctx: registry.ApplyResult()
        )
        self.addCleanup(registry._REGISTRY.pop, "pf", None)
        registry.define_scenario("lab", ("pf",), level=2)
        self.addCleanup(registry._SCENARIOS.pop, "lab", None)

    def _apply(self, env, feature=None):
        feature = feature or apply_feature(name="pf", level=1)
        with mock.patch.object(registry, "registered", return_value=(feature,)):
            return runtime.apply_all("sglang", env)

    def test_member_below_dial_applies_without_ik_all(self):
        feature = apply_feature(name="pf", level=1)
        with mock.patch.object(registry, "registered", return_value=(feature,)):
            report = runtime.apply_all("sglang", {"IK_WRAPPED": "1", "IK_SCENARIO": "lab"})
        self.assertTrue(report.outcomes[0].applied)
        self.assertEqual(report.outcomes[0].reason, "enabled by scenario: lab")

    def test_member_above_dial_skips(self):
        feature = apply_feature(name="pf", level=3)
        with mock.patch.object(registry, "registered", return_value=(feature,)):
            report = runtime.apply_all("sglang", {"IK_WRAPPED": "1", "IK_SCENARIO": "lab"})
        self.assertFalse(report.outcomes[0].enabled)
        self.assertIn("above the active level 2", report.outcomes[0].reason)

    def test_ik_all_unlocks_headroom_in_process_too(self):
        feature = apply_feature(name="pf", level=3)
        with mock.patch.object(registry, "registered", return_value=(feature,)):
            report = runtime.apply_all(
                "sglang", {"IK_WRAPPED": "1", "IK_SCENARIO": "lab", "IK_ALL": "3"}
            )
        self.assertTrue(report.outcomes[0].enabled)

    def test_explicit_ik_all_zero_beats_the_dial(self):
        # Old semantics straggler, moved to dial semantics: an explicit
        # IK_ALL below the scenario's verified level holds members down.
        report = self._apply({"IK_ALL": "0", "IK_WRAPPED": "1", "IK_SCENARIO": "lab"})
        outcome = report.outcomes[0]
        self.assertFalse(outcome.enabled)
        self.assertEqual(outcome.reason, "level 1 above the active level 0")

    def test_non_member_skipped_at_ik_all_three(self):
        other = apply_feature(name="other", level=1)
        report = self._apply(
            {"IK_ALL": "3", "IK_WRAPPED": "1", "IK_SCENARIO": "lab"},
            feature=other,
        )
        outcome = report.outcomes[0]
        self.assertFalse(outcome.enabled)
        self.assertEqual(outcome.reason, "not named by scenario: lab")

    def test_report_carries_the_scenario_name(self):
        report = self._apply({"IK_WRAPPED": "1", "IK_SCENARIO": "lab"})
        self.assertEqual(report.scenario, "lab")

    def test_unknown_scenario_falls_back_and_warns(self):
        report = self._apply({"IK_ALL": "1", "IK_WRAPPED": "1", "IK_SCENARIO": "nope"})
        self.assertIsNone(report.scenario)
        self.assertTrue(report.outcomes[0].enabled)  # level axis took over
        self.assertIn("unknown scenario 'nope'", runtime.render(report))

    def test_broken_scenario_degrades_to_warning_and_level_axis(self):
        # Launcher refused the exec, so this is only reachable by hand-wiring
        # the runtime — and even then it must never raise: warn once, fall
        # back to the level axis.
        registry.define_scenario("ghosty", ("pf", "ghost"), level=1)
        self.addCleanup(registry._SCENARIOS.pop, "ghosty", None)
        report = self._apply({"IK_WRAPPED": "1", "IK_SCENARIO": "ghosty", "IK_ALL": "1"})
        self.assertIsNone(report.scenario)
        self.assertTrue(report.outcomes[0].enabled)  # level axis took over
        self.assertTrue(any("ghost" in w for w in report.scenario_warnings))
        self.assertIn("ghost", runtime.render(report))

    def test_unwrapped_scenario_request_prints_the_gate_line(self):
        # A named scenario is an activation request exactly like IK_ALL>0:
        # absent wrapper marker + request = exactly one line naming the fix.
        report = self._apply({"IK_SCENARIO": "lab"})
        self.assertIn("IK_WRAPPED not set", runtime.render(report))

    def test_unwrapped_unknown_scenario_prints_both_lines(self):
        report = self._apply({"IK_SCENARIO": "nope"})
        text = runtime.render(report)
        self.assertIn("unknown scenario 'nope'", text)
        self.assertIn("IK_WRAPPED not set", text)

    def test_no_request_stays_byte_identical(self):
        # Blank value = unset: no lines at all, unwrapped and inert.
        report = self._apply({"IK_SCENARIO": "  "})
        self.assertEqual(runtime.render(report), "")


class TestRender(unittest.TestCase):
    def test_nothing_enabled_prints_nothing(self):
        feature = apply_feature()
        with mock.patch.object(registry, "registered", return_value=(feature,)):
            report = runtime.apply_all("sglang", {"IK_WRAPPED": "1"})
        self.assertEqual(runtime.render(report), "")

    def test_enabled_features_get_one_line_each(self):
        ok = apply_feature(name="ok")
        bad = apply_feature(
            name="bad",
            apply=lambda ctx: registry.ApplyResult(applied=False, note="no permission"),
        )
        wrong_engine = apply_feature(name="wrong", engines=("vllm",))
        features = (ok, bad, wrong_engine)
        with mock.patch.object(registry, "registered", return_value=features):
            report = runtime.apply_all(
                "sglang",
                {"IK_ALL": "1", "IK_WRONG": "1", "IK_WRAPPED": "1"},
            )
        text = runtime.render(report)
        self.assertIn("[inference-kit] ok: applied — ok\n", text)
        self.assertIn("[inference-kit] bad: NOT applied — no permission\n", text)
        # Gate-disabled features stay silent — unless the user forced them on,
        # in which case the silence would be a lie.
        self.assertIn("[inference-kit] wrong: skipped — ", text)

    def test_gate_disabled_unforced_feature_is_silent(self):
        feature = apply_feature(engines=("vllm",))
        with mock.patch.object(registry, "registered", return_value=(feature,)):
            report = runtime.apply_all("sglang", {"IK_ALL": "1", "IK_WRAPPED": "1"})
        self.assertEqual(runtime.render(report), "")

    def test_apply_warnings_get_a_line_each(self):
        feature = apply_feature(
            name="ok",
            apply=lambda ctx: registry.ApplyResult(
                applied=True, note="ok", warnings=("revision is unpinned",)
            ),
        )
        with mock.patch.object(registry, "registered", return_value=(feature,)):
            report = runtime.apply_all("sglang", {"IK_ALL": "1", "IK_WRAPPED": "1"})
        text = runtime.render(report)
        self.assertIn("[inference-kit] ok: applied — ok\n", text)
        self.assertIn("[inference-kit] ok: warning — revision is unpinned\n", text)

    def test_empty_note_renders_without_dangling_separator(self):
        feature = apply_feature(name="ok", apply=lambda ctx: registry.ApplyResult(applied=True))
        with mock.patch.object(registry, "registered", return_value=(feature,)):
            report = runtime.apply_all("sglang", {"IK_ALL": "1", "IK_WRAPPED": "1"})
        self.assertEqual(runtime.render(report), "[inference-kit] ok: applied\n")


class TestApplyAllConfigFileDefault(unittest.TestCase):
    def test_env_none_merges_config_file(self):
        config_file._reset()
        self.addCleanup(config_file._reset)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ik.toml")
            with open(path, "w") as fh:
                fh.write("level = 1\n")
            with mock.patch.dict(os.environ, {"IK_CONFIG_FILE": path}, clear=True):
                report = runtime.apply_all("sglang")
        self.assertEqual(report.level, 1)


if __name__ == "__main__":
    unittest.main()
