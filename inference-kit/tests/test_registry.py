import unittest
from unittest import mock

from inference_kit import deps, registry
from inference_kit.registry import ConfigError, Injection, SkipFeature

ARGV = ("sglang", "serve", "--model-path", "X")


def feature(name="demo", level=1, engines=("sglang",), plan=None, cost="none", requires=None):
    """A feature built without touching the module-level registry."""
    return registry.Feature(
        name=name,
        level=level,
        engines=frozenset(engines),
        plan=plan if plan is not None else (lambda ctx: Injection()),
        cost=cost,
        requires=requires or {},
    )


def plan_one(feat, env=None, engine="sglang", argv=ARGV):
    return registry.plan([feat], engine, argv, env or {})


class TestFeatureValidation(unittest.TestCase):
    def test_rejects_out_of_range_level(self):
        for level in (-1, 4):
            with self.subTest(level=level), self.assertRaises(ValueError):
                feature(level=level)

    def test_rejects_empty_engines(self):
        with self.assertRaises(ValueError):
            feature(engines=())

    def test_switch_name(self):
        self.assertEqual(feature(name="modelexpress").switch, "IK_MODELEXPRESS")


class TestReservedNames(unittest.TestCase):
    def test_rejects_reserved_names(self):
        for name in ("all", "wrapped", "dry_run", "feature_dir", "All"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                feature(name=name)

    def test_error_names_the_colliding_switch(self):
        with self.assertRaises(ValueError) as ctx:
            feature(name="all")
        self.assertIn("IK_ALL", str(ctx.exception))


class TestResolveLevel(unittest.TestCase):
    def test_default_is_inert(self):
        self.assertEqual(registry.resolve_level({}), 0)
        self.assertEqual(registry.DEFAULT_LEVEL, 0)

    def test_parses_and_clamps(self):
        self.assertEqual(registry.resolve_level({"IK_ALL": "2"}), 2)
        self.assertEqual(registry.resolve_level({"IK_ALL": " 3 "}), 3)
        self.assertEqual(registry.resolve_level({"IK_ALL": "9"}), 3)
        self.assertEqual(registry.resolve_level({"IK_ALL": "-5"}), 0)

    def test_garbage_falls_back_to_default(self):
        # A typo in IK_ALL must never block startup.
        self.assertEqual(registry.resolve_level({"IK_ALL": "high"}), 0)


class TestGateChain(unittest.TestCase):
    def test_level_gate(self):
        enabled = plan_one(feature(level=1), {"IK_ALL": "2"}).decisions[0]
        self.assertTrue(enabled.enabled)

        blocked = plan_one(feature(level=3), {"IK_ALL": "2"}).decisions[0]
        self.assertFalse(blocked.enabled)
        self.assertIn("level 3 > IK_ALL=2", blocked.reason)

    def test_explicit_on_bypasses_level(self):
        decision = plan_one(feature(level=3), {"IK_DEMO": "1"}).decisions[0]
        self.assertTrue(decision.enabled)
        self.assertIn("IK_DEMO=1", decision.reason)

    def test_explicit_off_beats_level(self):
        decision = plan_one(feature(level=1), {"IK_ALL": "3", "IK_DEMO": "0"}).decisions[0]
        self.assertFalse(decision.enabled)
        self.assertIn("IK_DEMO=0", decision.reason)

    def test_explicit_on_does_not_bypass_engine_gate(self):
        # Forcing on a feature that cannot inject into this engine is meaningless.
        decision = plan_one(
            feature(engines=("vllm",)), {"IK_DEMO": "1"}, engine="sglang"
        ).decisions[0]
        self.assertFalse(decision.enabled)
        self.assertIn("unsupported", decision.reason)
        self.assertIn("vllm", decision.reason)

    def test_unparseable_switch_is_ignored(self):
        decision = plan_one(feature(level=1), {"IK_ALL": "1", "IK_DEMO": "maybe"})
        self.assertTrue(decision.decisions[0].enabled)

    def test_every_skip_carries_a_reason(self):
        cases = [
            (feature(level=3), {"IK_ALL": "1"}),
            (feature(engines=("vllm",)), {"IK_ALL": "3"}),
            (feature(), {"IK_DEMO": "0"}),
            (
                feature(plan=lambda ctx: (_ for _ in ()).throw(SkipFeature("nope"))),
                {"IK_ALL": "3"},
            ),
        ]
        for feat, env in cases:
            with self.subTest(env=env):
                decision = plan_one(feat, env).decisions[0]
                self.assertFalse(decision.enabled)
                self.assertTrue(decision.reason, "a skip with no reason is a silent skip")


class TestPlanning(unittest.TestCase):
    def test_collects_env_and_argv(self):
        def build(ctx):
            return Injection(env={"MX_A": "1"}, argv=("--load-format", "x"), note="transport=nixl")

        result = plan_one(feature(plan=build), {"IK_ALL": "1"})
        self.assertEqual(result.env, {"MX_A": "1"})
        self.assertEqual(result.argv_extra, ("--load-format", "x"))
        self.assertEqual(result.decisions[0].injection.note, "transport=nixl")
        self.assertFalse(result.is_noop)

    def test_skip_feature_is_recorded_not_raised(self):
        def build(ctx):
            raise SkipFeature("modelexpress is not installed")

        result = plan_one(feature(plan=build), {"IK_ALL": "1"})
        self.assertFalse(result.decisions[0].enabled)
        self.assertIn("not installed", result.decisions[0].reason)
        self.assertTrue(result.is_noop)

    def test_skip_feature_is_a_warning_so_a_noop_plan_still_reports_it(self):
        # A lone skipped feature leaves the plan a no-op, and a no-op plan
        # prints no Summary — the warning is what keeps the reason visible.
        def build(ctx):
            raise SkipFeature("cannot determine the vllm version")

        result = plan_one(feature(plan=build), {"IK_ALL": "1"})

        self.assertTrue(result.is_noop)
        self.assertEqual(result.warnings, ("demo: skipped — cannot determine the vllm version",))

    def test_feature_that_declines_without_a_reason_still_warns(self):
        def build(ctx):
            raise SkipFeature()

        result = plan_one(feature(plan=build), {"IK_ALL": "1"})

        self.assertEqual(result.warnings, ("demo: skipped — skipped by feature",))

    def test_config_error_propagates(self):
        def build(ctx):
            raise ConfigError("central mode but backend is k8s-service")

        with self.assertRaises(ConfigError):
            plan_one(feature(plan=build), {"IK_ALL": "1"})

    def test_unrecognized_engine_yields_inert_plan(self):
        def build(ctx):  # pragma: no cover - must never run
            raise AssertionError("plan ran for an unrecognized engine")

        result = registry.plan([feature(plan=build)], None, ARGV, {"IK_ALL": "3"})
        self.assertTrue(result.is_noop)
        self.assertEqual(result.decisions, ())
        self.assertIsNone(result.engine)


class TestUserValueWins(unittest.TestCase):
    def test_existing_env_is_never_overwritten(self):
        def build(ctx):
            return Injection(env={"MX_MODEL_REVISION": "injected"})

        env = {"IK_ALL": "1", "MX_MODEL_REVISION": "mine"}
        result = plan_one(feature(plan=build), env)
        self.assertNotIn("MX_MODEL_REVISION", result.env)
        self.assertEqual(result.decisions[0].injection.env, {})
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("kept user's", result.warnings[0])

    def test_identical_user_value_is_not_a_warning(self):
        def build(ctx):
            return Injection(env={"MX_A": "same"})

        result = plan_one(feature(plan=build), {"IK_ALL": "1", "MX_A": "same"})
        self.assertEqual(result.warnings, ())
        self.assertEqual(result.env, {"MX_A": "same"})

    def test_argv_has_flag(self):
        ctx = registry.Context(
            engine="sglang",
            argv=("sglang", "serve", "--load-format=dummy", "--tp", "8"),
            env={},
        )
        self.assertTrue(ctx.argv_has_flag("--load-format"))
        self.assertTrue(ctx.argv_has_flag("--tp"))
        self.assertFalse(ctx.argv_has_flag("--model-path"))
        self.assertFalse(ctx.argv_has_flag("--load"))


class TestConflicts(unittest.TestCase):
    def test_first_feature_wins_and_conflict_is_reported(self):
        first = feature(name="a", plan=lambda ctx: Injection(env={"K": "1"}))
        second = feature(name="b", plan=lambda ctx: Injection(env={"K": "2"}))

        result = registry.plan([first, second], "sglang", ARGV, {"IK_ALL": "1"})
        self.assertEqual(result.env, {"K": "1"})
        self.assertEqual(len(result.warnings), 1)
        self.assertIn("conflict on K", result.warnings[0])
        self.assertIn("a set", result.warnings[0])

    def test_agreeing_features_do_not_conflict(self):
        first = feature(name="a", plan=lambda ctx: Injection(env={"K": "1"}))
        second = feature(name="b", plan=lambda ctx: Injection(env={"K": "1"}))

        result = registry.plan([first, second], "sglang", ARGV, {"IK_ALL": "1"})
        self.assertEqual(result.warnings, ())

    def test_argv_order_follows_feature_order(self):
        first = feature(name="a", plan=lambda ctx: Injection(argv=("--one",)))
        second = feature(name="b", plan=lambda ctx: Injection(argv=("--two",)))

        result = registry.plan([first, second], "sglang", ARGV, {"IK_ALL": "1"})
        self.assertEqual(result.argv_extra, ("--one", "--two"))


class TestFeatureWarnings(unittest.TestCase):
    def test_feature_warnings_reach_the_plan(self):
        def build(ctx):
            return Injection(warnings=("revision is unpinned",))

        result = plan_one(feature(plan=build), {"IK_ALL": "1"})
        self.assertEqual(result.warnings, ("demo: revision is unpinned",))
        self.assertEqual(result.decisions[0].injection.warnings, ("revision is unpinned",))

    def test_warnings_do_not_disable_the_feature(self):
        def build(ctx):
            return Injection(env={"K": "v"}, warnings=("heads up",))

        result = plan_one(feature(plan=build), {"IK_ALL": "1"})
        self.assertTrue(result.decisions[0].enabled)
        self.assertEqual(result.env, {"K": "v"})


class TestRegistration(unittest.TestCase):
    def test_importing_the_package_registers_nothing(self):
        # `import inference_kit` must stay side-effect free; only the CLI (or an
        # explicit `import inference_kit.features`) may populate the registry.
        import subprocess
        import sys

        code = "import inference_kit as k; print(len(k.registry.registered()))"
        out = subprocess.run(
            [sys.executable, "-c", "import inference_kit.registry as r; " + code],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(out.stdout.strip(), "0")


def apply_feature(name="pf", level=1, engines=("sglang",), apply=None, cost="none", requires=None):
    """An in-process feature built without touching the module registry."""
    return registry.Feature(
        name=name,
        level=level,
        engines=frozenset(engines),
        apply=apply if apply is not None else (lambda ctx: registry.ApplyResult(applied=True)),
        cost=cost,
        requires=requires or {},
    )


class TestProcessFeatures(unittest.TestCase):
    def test_feature_declares_exactly_one_of_plan_apply(self):
        with self.assertRaises(ValueError):
            registry.Feature(name="x", level=1, engines=frozenset({"sglang"}))
        with self.assertRaises(ValueError):
            registry.Feature(
                name="x",
                level=1,
                engines=frozenset({"sglang"}),
                plan=lambda ctx: Injection(),
                apply=lambda ctx: registry.ApplyResult(applied=True),
            )

    def test_enabled_process_feature_injects_nothing(self):
        result = plan_one(apply_feature(), {"IK_ALL": "1"})
        self.assertEqual(result.env, {})
        self.assertEqual(result.argv_extra, ())
        # Something IS happening — just not at exec time. A no-op summary
        # would hide the feature entirely.
        self.assertFalse(result.is_noop)

    def test_enabled_process_feature_is_explained_in_the_summary(self):
        result = plan_one(apply_feature(), {"IK_ALL": "1"})
        decision = result.decisions[0]
        self.assertTrue(decision.enabled)
        self.assertIn("level 1 <= IK_ALL=1", decision.reason)
        self.assertIn("in-process", decision.injection.note)

        from inference_kit.cli import render_summary

        self.assertIn("in-process", render_summary(result))

    def test_disabled_process_feature_is_skipped_with_reason(self):
        result = plan_one(apply_feature(), {})
        decision = result.decisions[0]
        self.assertFalse(decision.enabled)
        self.assertIn("level 1 > IK_ALL=0", decision.reason)


class TestRequires(unittest.TestCase):
    """``Feature.requires``: what the engine must be able to import."""

    ON = {"IK_ALL": "1"}

    def probe(self, present):
        """Make exactly the import names in ``present`` findable."""
        patcher = mock.patch.object(
            deps,
            "locate",
            side_effect=lambda name: object() if name in present else None,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_defaults_to_empty(self):
        self.assertEqual(feature().requires, {})

    def test_register_accepts_declared_requires(self):
        requires = {"demo.pkg": "demo-pkg"}
        feat = registry.register(
            "requires_probe",
            level=1,
            engines=("sglang",),
            plan=lambda ctx: Injection(),
            requires=requires,
        )
        self.assertEqual(feat.requires, requires)
        self.addCleanup(registry._REGISTRY.pop, "requires_probe", None)

    def test_rejects_blank_entries(self):
        for requires in ({"": "demo-pkg"}, {"demo.pkg": ""}, {"demo.pkg": "  "}):
            with self.subTest(requires=requires), self.assertRaises(ValueError):
                feature(requires=requires)

    def test_requires_is_an_immutable_snapshot_of_the_callers_dict(self):
        declared = {"demo.pkg": "demo-pkg"}
        feat = feature(requires=declared)
        declared["other.pkg"] = "other-pkg"

        self.assertEqual(feat.requires, {"demo.pkg": "demo-pkg"})
        with self.assertRaises(TypeError):
            feat.requires["other.pkg"] = "other-pkg"

    def test_feature_with_requires_stays_hashable(self):
        feat = feature(requires={"demo.pkg": "demo-pkg"})

        self.assertEqual(len({feat, feat}), 1)

    def test_equal_declarations_hash_equal_whatever_the_key_order(self):
        def plan(ctx):
            return Injection()

        first = feature(plan=plan, requires={"a.pkg": "pkg-a", "b.pkg": "pkg-b"})
        second = feature(plan=plan, requires={"b.pkg": "pkg-b", "a.pkg": "pkg-a"})

        self.assertEqual(first, second)
        self.assertEqual(hash(first), hash(second))
        self.assertEqual(len({first, second}), 1)

    def test_missing_dependency_skips_before_plan_runs(self):
        calls = []

        def plan(ctx):
            calls.append(ctx)
            return Injection(argv=("--injected",))

        self.probe(present=set())
        result = plan_one(feature(plan=plan, requires={"demo.pkg": "demo-pkg"}), self.ON)

        self.assertEqual(calls, [])
        self.assertEqual(result.argv_extra, ())
        decision = result.decisions[0]
        self.assertFalse(decision.enabled)
        self.assertIn("demo-pkg not installed (demo.pkg)", decision.reason)
        self.assertIn("pip install demo-pkg", decision.reason)

    def test_skip_is_a_warning_so_a_lone_feature_is_never_silently_dropped(self):
        # A single skipped feature makes the plan a no-op, and a no-op plan
        # prints no Summary — the warning is what keeps the skip visible.
        self.probe(present=set())
        result = plan_one(feature(requires={"demo.pkg": "demo-pkg"}), self.ON)

        self.assertTrue(result.is_noop)
        self.assertEqual(len(result.warnings), 1)
        self.assertTrue(result.warnings[0].startswith("demo: "))
        self.assertIn("pip install demo-pkg", result.warnings[0])

    def test_present_dependencies_leave_the_feature_alone(self):
        self.probe(present={"demo.pkg"})
        result = plan_one(feature(requires={"demo.pkg": "demo-pkg"}), self.ON)

        self.assertTrue(result.decisions[0].enabled)
        self.assertEqual(result.warnings, ())

    def test_only_the_absent_dependency_is_named(self):
        self.probe(present={"demo.here"})
        result = plan_one(
            feature(requires={"demo.here": "demo-here", "demo.gone": "demo-gone"}),
            self.ON,
        )

        self.assertIn("demo-gone", result.decisions[0].reason)
        self.assertNotIn("demo-here", result.decisions[0].reason)

    def test_feature_without_requires_never_probes(self):
        with mock.patch.object(deps, "locate") as probe:
            plan_one(feature())
        probe.assert_not_called()

    def test_explicit_off_skips_before_the_probe(self):
        self.probe(present=set())
        result = plan_one(feature(requires={"demo.pkg": "demo-pkg"}), {"IK_DEMO": "0"})

        self.assertIn("disabled by IK_DEMO=0", result.decisions[0].reason)
        self.assertEqual(result.warnings, ())

    def test_level_gate_skips_before_the_probe(self):
        with mock.patch.object(deps, "locate") as probe:
            result = plan_one(feature(level=2, requires={"demo.pkg": "demo-pkg"}))
        probe.assert_not_called()
        self.assertFalse(result.decisions[0].enabled)
        self.assertEqual(result.warnings, ())

    def test_in_process_feature_is_skipped_in_the_summary_too(self):
        self.probe(present=set())
        result = plan_one(apply_feature(requires={"demo.pkg": "demo-pkg"}), self.ON)

        decision = result.decisions[0]
        self.assertFalse(decision.enabled)
        self.assertIn("pip install demo-pkg", decision.reason)


class TestIsForced(unittest.TestCase):
    def test_reads_only_an_explicit_on_switch(self):
        feat = feature(name="demo")
        self.assertTrue(registry.is_forced(feat, {"IK_DEMO": "1"}))
        self.assertFalse(registry.is_forced(feat, {"IK_DEMO": "0"}))
        self.assertFalse(registry.is_forced(feat, {}))
        self.assertFalse(registry.is_forced(feat, {"IK_DEMO": "maybe"}))


class TestIsWrapped(unittest.TestCase):
    def test_absent_marker_is_not_wrapped(self):
        self.assertFalse(registry.is_wrapped({}))
        self.assertFalse(registry.is_wrapped({"IK_WRAPPED": ""}))

    def test_truthy_values_count_as_wrapped(self):
        for raw in ["1", "true", "yes", "on", " 1 "]:
            with self.subTest(raw=raw):
                self.assertTrue(registry.is_wrapped({"IK_WRAPPED": raw}))

    def test_falsy_and_junk_values_are_not_wrapped(self):
        for raw in ["0", "false", "off", "maybe"]:
            with self.subTest(raw=raw):
                self.assertFalse(registry.is_wrapped({"IK_WRAPPED": raw}))

    def test_marker_name_is_stable(self):
        self.assertEqual(registry.WRAPPED, "IK_WRAPPED")


if __name__ == "__main__":
    unittest.main()
