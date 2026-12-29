import unittest
from unittest import mock

from inference_kit import deps, registry, runtime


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


if __name__ == "__main__":
    unittest.main()
