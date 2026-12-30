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
    def test_config_file_is_reserved(self):
        # IK_CONFIG_FILE is the launcher's config-file path: a feature switch
        # of that name would be read as a path and fail the launch (exit 78).
        self.assertIn("config_file", registry._RESERVED_NAMES)
        with self.assertRaises(ValueError) as ctx:
            feature(name="config_file")
        self.assertIn("IK_CONFIG_FILE", str(ctx.exception))

    def test_rejects_reserved_names(self):
        for name in (
            "all",
            "wrapped",
            "dry_run",
            "engine_plugins_block",
            "extension_dir",
            "All",
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                feature(name=name)

    def test_every_framework_variable_name_is_refused(self):
        # Iterating the set itself pins the union: every name the launcher
        # owns a variable for is unavailable as a feature name.
        for name in registry._RESERVED_NAMES:
            with self.subTest(name=name), self.assertRaises(ValueError) as ctx:
                feature(name=name)
            self.assertIn("reserved", str(ctx.exception))

    def test_error_names_the_colliding_switch(self):
        with self.assertRaises(ValueError) as ctx:
            feature(name="all")
        self.assertIn("IK_ALL", str(ctx.exception))

    def test_ordinary_names_are_fine(self):
        self.assertNotIn(feature(name="ordinary").name, registry._RESERVED_NAMES)


class TestConflictsPlugins(unittest.TestCase):
    def test_defaults_to_empty(self):
        self.assertEqual(feature().conflicts_plugins, frozenset())

    def test_register_accepts_declared_conflicts(self):
        feat = registry.register(
            "conflicter",
            level=1,
            engines=("sglang",),
            plan=lambda ctx: Injection(),
            conflicts_plugins=("rival_plugin", "another"),
        )
        self.assertEqual(feat.conflicts_plugins, frozenset({"rival_plugin", "another"}))
        self.addCleanup(registry._REGISTRY.pop, "conflicter", None)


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


class TestPlanCrashIsolation(unittest.TestCase):
    """A plan() that crashes or returns garbage costs its feature alone,
    never the launch. IK_EXTENSION_DIR extension modules register through the
    same registry.register and run through the same plan() — this is the
    bar they are held to, same as built-ins."""

    @staticmethod
    def _crashing(_ctx):
        raise RuntimeError("plugin bug")

    def test_crash_is_recorded_not_raised(self):
        result = plan_one(feature(plan=self._crashing), {"IK_ALL": "1"})
        decision = result.decisions[0]
        self.assertFalse(decision.enabled)
        self.assertIn("plan() raised RuntimeError: plugin bug", decision.reason)

    def test_crash_warns_even_when_the_plan_is_otherwise_a_noop(self):
        # Forced + crashed + nothing else enabled: is_noop would suppress
        # the summary, and a silent skip is indistinguishable from "helped".
        result = plan_one(feature(plan=self._crashing), {"IK_DEMO": "1"})
        self.assertTrue(result.is_noop)
        self.assertEqual(
            result.warnings,
            ("demo: plan() raised RuntimeError: plugin bug",),
        )

    def test_crashing_feature_does_not_starve_healthy_ones(self):
        healthy = feature(name="healthy", plan=lambda ctx: Injection(env={"K": "v"}))

        result = registry.plan(
            [healthy, feature(name="crashy", plan=self._crashing)],
            "sglang",
            ARGV,
            {"IK_ALL": "1"},
        )

        self.assertEqual(result.env, {"K": "v"})
        decisions = {d.feature.name: d for d in result.decisions}
        self.assertTrue(decisions["healthy"].enabled)
        self.assertFalse(decisions["crashy"].enabled)
        self.assertIn("crashy: plan() raised RuntimeError", result.warnings[0])

    def test_non_injection_return_is_handled_as_misbehavior(self):
        # A plan that forgets `return` hands None to the merge loop, which
        # would AttributeError *outside* the crash guard — same violation,
        # same treatment.
        result = plan_one(feature(plan=lambda ctx: None), {"IK_ALL": "1"})

        decision = result.decisions[0]
        self.assertFalse(decision.enabled)
        self.assertIn("plan() returned None", decision.reason)
        self.assertEqual(result.warnings, ("demo: plan() returned None",))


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
        self.assertIn("in-tree feature 'a' set", result.warnings[0])

    def test_conflict_warning_names_the_source_class_of_both_sides(self):
        in_tree = registry.Feature(
            name="base_a",
            level=1,
            engines=frozenset({"sglang"}),
            plan=lambda ctx: Injection(env={"IK_X": "1"}),
        )
        ext_late = registry.Feature(
            name="late_b",
            level=1,
            engines=frozenset({"sglang"}),
            plan=lambda ctx: Injection(env={"IK_X": "2"}),
        )
        plan = registry.plan(
            [in_tree, ext_late],
            "sglang",
            ARGV,
            {"IK_ALL": "1"},
            external=frozenset({"late_b"}),
        )
        self.assertEqual(plan.env["IK_X"], "1")  # first registered still wins
        self.assertTrue(
            any(
                "in-tree feature 'base_a'" in w and "extension 'late_b'" in w for w in plan.warnings
            ),
            plan.warnings,
        )

    def test_conflict_warning_defaults_to_in_tree_when_external_unset(self):
        in_tree = registry.Feature(
            name="base_a",
            level=1,
            engines=frozenset({"sglang"}),
            plan=lambda ctx: Injection(env={"IK_X": "1"}),
        )
        late = registry.Feature(
            name="late_b",
            level=1,
            engines=frozenset({"sglang"}),
            plan=lambda ctx: Injection(env={"IK_X": "2"}),
        )
        plan = registry.plan([in_tree, late], "sglang", ARGV, {"IK_ALL": "1"})
        self.assertTrue(
            any("in-tree feature 'late_b'" in w for w in plan.warnings),
            plan.warnings,
        )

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
    def test_feature_declares_at_least_one_of_plan_apply(self):
        with self.assertRaises(ValueError) as caught:
            registry.Feature(name="x", level=1, engines=frozenset({"sglang"}))
        self.assertIn("at least one", str(caught.exception))
        # Both halves in one feature is a valid shape: the exec path runs
        # plan, the engine process runs apply.
        both = registry.Feature(
            name="x",
            level=1,
            engines=frozenset({"sglang"}),
            plan=lambda ctx: Injection(env={"A": "1"}),
            apply=lambda ctx: registry.ApplyResult(applied=True),
        )
        result = plan_one(both, {"IK_ALL": "1"})
        self.assertEqual(result.env, {"A": "1"})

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


class TestFeatureParams(unittest.TestCase):
    def setUp(self):
        # Probe features must not leak into the global registry: other
        # suites iterate registered() (e.g. cli's usage test).
        self._saved = dict(registry._REGISTRY)

        def _restore():
            registry._REGISTRY.clear()
            registry._REGISTRY.update(self._saved)

        self.addCleanup(_restore)

    def test_params_default_to_empty(self):
        feature = registry.register(
            "params_probe_default",
            level=1,
            engines=("sglang",),
            plan=lambda ctx: Injection(),
        )
        self.assertEqual(feature.params, {})

    def test_params_target_must_be_ik_variable(self):
        with self.assertRaises(ValueError):
            registry.register(
                "params_probe_bad",
                level=1,
                engines=("sglang",),
                plan=lambda ctx: Injection(),
                params={"url": "MX_SERVER_ADDRESS"},
            )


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


class ScenarioCase(unittest.TestCase):
    """Isolation for tests that define scenarios in the module registry."""

    def setUp(self):
        self._saved_scenarios = dict(registry._SCENARIOS)
        self.addCleanup(self._restore_scenarios)

    def _restore_scenarios(self):
        registry._SCENARIOS.clear()
        registry._SCENARIOS.update(self._saved_scenarios)


class TestDefineScenario(ScenarioCase):
    def test_defines_and_returns_the_scenario(self):
        scenario = registry.define_scenario("lab", ("pf", "mx"), level=1)
        self.assertEqual(scenario.name, "lab")
        self.assertEqual(scenario.features, frozenset({"pf", "mx"}))
        self.assertIs(registry._SCENARIOS["lab"], scenario)

    def test_duplicate_name_is_refused(self):
        registry.define_scenario("lab", (), level=1)
        with self.assertRaises(ValueError) as ctx:
            registry.define_scenario("lab", ("pf",), level=1)
        self.assertIn("already defined", str(ctx.exception))

    def test_blank_name_is_refused(self):
        for name in ("", "   "):
            with self.subTest(name=name), self.assertRaises(ValueError):
                registry.define_scenario(name, (), level=1)

    def test_name_is_stored_stripped(self):
        scenario = registry.define_scenario("  lab  ", (), level=1)
        self.assertEqual(scenario.name, "lab")
        self.assertIn("lab", registry._SCENARIOS)

    def test_empty_feature_list_is_a_legal_baseline(self):
        scenario = registry.define_scenario("baseline", (), level=1)
        self.assertEqual(scenario.features, frozenset())

    def test_scenario_name_is_reserved_for_features(self):
        with self.assertRaises(ValueError) as ctx:
            feature(name="scenario")
        self.assertIn("reserved", str(ctx.exception))

    def test_level_is_stored_on_the_scenario(self):
        scenario = registry.define_scenario("lab", ("pf",), level=2)
        self.assertEqual(scenario.level, 2)

    def test_level_out_of_range_is_refused_at_define_time(self):
        for level in (-1, 4):
            with self.subTest(level=level), self.assertRaises(ValueError) as ctx:
                registry.define_scenario("lab", (), level=level)
            self.assertIn("outside", str(ctx.exception))

    def test_level_is_a_required_keyword(self):
        with self.assertRaises(TypeError):
            registry.define_scenario("lab", ())


class TestResolveScenario(ScenarioCase):
    def setUp(self):
        super().setUp()
        self.pf = registry.register(
            "pf", level=1, engines=("sglang",), plan=lambda ctx: Injection()
        )
        self.addCleanup(registry._REGISTRY.pop, "pf", None)

    def test_unset_means_none_without_warnings(self):
        for env in ({}, {"IK_SCENARIO": "   "}):
            with self.subTest(env=env):
                resolution = registry.resolve_scenario(env)
                self.assertIsNone(resolution.scenario)
                self.assertEqual(resolution.warnings, ())
                self.assertEqual(resolution.broken, ())

    def test_known_name_resolves_with_stripping(self):
        registry.define_scenario("lab", ("pf",), level=1)
        resolution = registry.resolve_scenario({"IK_SCENARIO": " lab "})
        self.assertEqual(resolution.scenario.name, "lab")
        self.assertEqual(resolution.warnings, ())
        self.assertEqual(resolution.broken, ())

    def test_match_is_exact_and_case_sensitive(self):
        registry.define_scenario("lab", (), level=1)
        self.assertIsNone(registry.resolve_scenario({"IK_SCENARIO": "LAB"}).scenario)

    def test_unknown_name_is_soft_not_broken(self):
        resolution = registry.resolve_scenario({"IK_SCENARIO": "nope"})
        self.assertIsNone(resolution.scenario)
        self.assertEqual(resolution.broken, ())
        self.assertEqual(
            resolution.warnings,
            ("unknown scenario 'nope' — falling back to IK_ALL level axis",),
        )

    def test_missing_member_is_broken(self):
        registry.define_scenario("lab", ("pf", "ghost"), level=1)
        resolution = registry.resolve_scenario({"IK_SCENARIO": "lab"})
        self.assertIsNone(resolution.scenario)
        self.assertEqual(resolution.warnings, ())
        self.assertEqual(len(resolution.broken), 1)
        self.assertIn("lab", resolution.broken[0])
        self.assertIn("ghost", resolution.broken[0])

    def test_engine_incompatible_member_is_broken(self):
        registry.define_scenario("lab", ("pf",), level=1)
        resolution = registry.resolve_scenario({"IK_SCENARIO": "lab"}, engine="vllm")
        self.assertIsNone(resolution.scenario)
        self.assertEqual(len(resolution.broken), 1)
        self.assertIn("engine", resolution.broken[0])
        clean = registry.resolve_scenario({"IK_SCENARIO": "lab"}, engine="sglang")
        self.assertEqual(clean.scenario.name, "lab")
        self.assertEqual(clean.broken, ())

    def test_no_engine_arg_skips_the_compat_check(self):
        registry.define_scenario("lab", ("pf",), level=1)
        resolution = registry.resolve_scenario({"IK_SCENARIO": "lab"})
        self.assertEqual(resolution.scenario.name, "lab")


class TestScenarioIntegrityRefusal(ScenarioCase):
    def setUp(self):
        super().setUp()
        self.pf = registry.register(
            "pf", level=1, engines=("sglang",), plan=lambda ctx: Injection()
        )
        self.addCleanup(registry._REGISTRY.pop, "pf", None)

    def test_plan_refuses_a_broken_scenario(self):
        registry.define_scenario("lab", ("pf", "ghost"), level=1)
        with self.assertRaises(ConfigError) as ctx:
            registry.plan([self.pf], "sglang", ARGV, {"IK_SCENARIO": "lab"})
        self.assertIn("ghost", str(ctx.exception))
        self.assertIn("lab", str(ctx.exception))

    def test_plan_refuses_an_engine_incompatible_scenario(self):
        registry.define_scenario("lab", ("pf",), level=1)
        with self.assertRaises(ConfigError) as ctx:
            registry.plan([self.pf], "vllm", ARGV, {"IK_SCENARIO": "lab"})
        self.assertIn("engine", str(ctx.exception))

    def test_unknown_scenario_still_plans_soft(self):
        plan = registry.plan([self.pf], "sglang", ARGV, {"IK_SCENARIO": "nope"})
        self.assertIsNone(plan.scenario)
        self.assertEqual(len(plan.warnings), 1)

    def test_config_error_docstring_promises_no_absolute_zero(self):
        # Spec acceptance #15: IK_ALL=0 is the escape hatch only in the
        # absence of explicit gestures. (Kept from the pre-transaction
        # TestResolveScenario; it pins the ConfigError contract, not the
        # resolve shape.)
        doc = registry.ConfigError.__doc__
        self.assertIn("escape hatch", doc)
        self.assertIn("IK_SCENARIO", doc)
        self.assertNotIn("no features run, so no plan runs", doc)


class TestEffectiveDial(ScenarioCase):
    """The scenario slot is a boundary plus the effective dial."""

    def setUp(self):
        super().setUp()
        self.inside = self._register("inside", 1)
        self.headroom = self._register("headroom", 3)
        self.outside = self._register("outside", 1)
        registry.define_scenario("lab", ("inside", "headroom"), level=2)

    def _register(self, name, level):
        feat = registry.register(
            name, level=level, engines=("sglang",), plan=lambda ctx: Injection()
        )
        self.addCleanup(registry._REGISTRY.pop, name, None)
        return feat

    def _decisions(self, env):
        plan = registry.plan([self.inside, self.headroom, self.outside], "sglang", ARGV, env)
        return {d.feature.name: d for d in plan.decisions}, plan

    def test_default_is_the_verified_dial(self):
        decisions, plan = self._decisions({"IK_SCENARIO": "lab"})
        self.assertEqual(plan.level, 2)
        self.assertEqual(plan.level_source, "scenario")
        self.assertEqual(plan.scenario_dial, 2)
        self.assertTrue(decisions["inside"].enabled)
        self.assertEqual(decisions["inside"].reason, "enabled by scenario: lab")
        self.assertFalse(decisions["headroom"].enabled)
        self.assertEqual(decisions["headroom"].reason, "level 3 above the active level 2")

    def test_explicit_ik_all_overrides_the_dial(self):
        decisions, plan = self._decisions({"IK_SCENARIO": "lab", "IK_ALL": "3"})
        self.assertEqual(plan.level, 3)
        self.assertEqual(plan.level_source, "ik_all")
        self.assertTrue(decisions["headroom"].enabled)  # headroom unlocked

    def test_explicit_ik_all_below_dial_disables_members(self):
        decisions, _ = self._decisions({"IK_SCENARIO": "lab", "IK_ALL": "0"})
        self.assertFalse(decisions["inside"].enabled)
        self.assertEqual(decisions["inside"].reason, "level 1 above the active level 0")

    def test_boundary_beats_ik_all(self):
        decisions, _ = self._decisions({"IK_SCENARIO": "lab", "IK_ALL": "3"})
        self.assertFalse(decisions["outside"].enabled)
        self.assertEqual(decisions["outside"].reason, "not named by scenario: lab")

    def test_explicit_off_beats_membership(self):
        decisions, _ = self._decisions({"IK_SCENARIO": "lab", "IK_INSIDE": "0"})
        self.assertFalse(decisions["inside"].enabled)
        self.assertIn("IK_INSIDE=0", decisions["inside"].reason)

    def test_explicit_on_adds_a_non_member(self):
        decisions, _ = self._decisions({"IK_SCENARIO": "lab", "IK_OUTSIDE": "1"})
        self.assertTrue(decisions["outside"].enabled)
        self.assertIn("IK_OUTSIDE=1", decisions["outside"].reason)

    def test_engine_gate_still_holds(self):
        vllm_only = registry.register(
            "vllm_only", level=1, engines=("vllm",), plan=lambda ctx: Injection()
        )
        self.addCleanup(registry._REGISTRY.pop, "vllm_only", None)
        plan = registry.plan([self.inside, vllm_only], "sglang", ARGV, {})
        self.assertFalse({d.feature.name: d for d in plan.decisions}["vllm_only"].enabled)

    def test_plan_records_the_scenario_name(self):
        self.assertEqual(self._decisions({"IK_SCENARIO": "lab"})[1].scenario, "lab")

    def test_plan_scenario_is_none_without_the_variable(self):
        self.assertIsNone(self._decisions({"IK_ALL": "1"})[1].scenario)

    def test_no_scenario_keeps_the_level_axis(self):
        decisions, plan = self._decisions({"IK_ALL": "2"})
        self.assertEqual(plan.level_source, "ik_all")
        self.assertIsNone(plan.scenario_dial)
        self.assertTrue(decisions["inside"].enabled)
        self.assertTrue(decisions["outside"].enabled)
        self.assertFalse(decisions["headroom"].enabled)

    def test_empty_scenario_gives_level_source_scenario(self):
        registry.define_scenario("empty", (), level=0)
        _, plan = self._decisions({"IK_SCENARIO": "empty"})
        self.assertEqual(plan.scenario, "empty")
        self.assertEqual(plan.level_source, "scenario")
        self.assertEqual(plan.scenario_dial, 0)
        for decision in plan.decisions:
            self.assertFalse(decision.enabled)

    def test_unknown_scenario_falls_back_to_the_level_axis(self):
        decisions, plan = self._decisions({"IK_ALL": "1", "IK_SCENARIO": "nope"})
        self.assertTrue(decisions["inside"].enabled)
        self.assertIsNone(plan.scenario)
        self.assertEqual(len(plan.warnings), 1)

    # -- Preserved from Task 3: static integrity is a transaction. ---------

    def test_engine_incompatible_member_refuses_instead_of_partial_apply(self):
        # Static integrity is a transaction: a member that cannot support
        # this engine refuses the whole launch rather than silently running
        # the scenario one leg short. The engine gate itself (for forced or
        # level-enabled features) is covered by TestGateChain.
        vllm_only = registry.register(
            "vllm_only",
            level=1,
            engines=("vllm",),
            plan=lambda ctx: Injection(),
        )
        self.addCleanup(registry._REGISTRY.pop, "vllm_only", None)
        registry.define_scenario("mixed", ("inside", "vllm_only"), level=1)
        with self.assertRaises(ConfigError) as ctx:
            registry.plan([self.inside, vllm_only], "sglang", ARGV, {"IK_SCENARIO": "mixed"})
        self.assertIn("do not support engine 'sglang'", str(ctx.exception))

    def test_unregistered_members_refuse_the_plan(self):
        # A scenario wearing a verified name with missing members is silent
        # drift onto the wrong path — the launcher refuses instead of
        # warning and activating the rest.
        registry.define_scenario("ghosty", ("inside", "ghost"), level=1)
        with self.assertRaises(ConfigError) as ctx:
            self._decisions({"IK_SCENARIO": "ghosty"})
        self.assertIn("unregistered feature(s) ghost", str(ctx.exception))

    def test_unrecognized_command_skips_the_mechanism_entirely(self):
        plan = registry.plan([self.inside], None, ARGV, {"IK_SCENARIO": "nope"})
        self.assertEqual(plan.decisions, ())
        self.assertEqual(plan.warnings, ())
        self.assertIsNone(plan.scenario)


if __name__ == "__main__":
    unittest.main()
