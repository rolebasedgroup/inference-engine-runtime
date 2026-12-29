import unittest
from unittest import mock

from inference_kit.features import numa_affinity
from inference_kit.registry import Context, SkipFeature

AUTO_BIND_SWITCH = "SGLANG_AUTO_NUMA_BIND"


def context(**env):
    return Context(
        engine="sglang",
        argv=("sglang", "serve", "--model-path", "Qwen/Qwen3-8B", "--tp", "4"),
        env=env,
    )


def vllm_context(argv=None, **env):
    return Context(
        engine="vllm",
        argv=tuple(argv if argv is not None else ("vllm", "serve", "Qwen/Qwen3-8B")),
        env=env,
    )


def run(ctx, version="0.5.18", numactl=True, nodes=2):
    """Plan with the engine version and host probes pinned, so tests
    describe dispatch, not whatever happens to be installed locally."""
    with (
        mock.patch.object(numa_affinity, "installed_version", return_value=version),
        mock.patch.object(numa_affinity, "_numactl_available", return_value=numactl),
        mock.patch.object(numa_affinity, "_numa_node_count", return_value=nodes),
    ):
        return numa_affinity.plan(ctx)


class TestSGLangReminders(unittest.TestCase):
    """Every sglang release either binds NUMA itself or predates the
    mechanism — so the sglang half never injects, it explains."""

    def test_release_with_default_on_auto_bind_reminds(self):
        for version in ("0.5.18", "0.5.19", "0.6.0"):
            with self.subTest(version=version):
                with self.assertRaises(SkipFeature) as caught:
                    run(context(), version=version)
                reason = str(caught.exception)
                self.assertIn("auto-binds", reason)
                self.assertIn("nothing to add", reason)

    def test_release_where_binding_landed_reminds(self):
        # 0.5.10 through 0.5.17: binding happens on NVIDIA platforms, but
        # SGLANG_AUTO_NUMA_BIND is not yet consulted (wired in 0.5.18).
        for version in ("0.5.10", "0.5.12", "0.5.17"):
            with self.subTest(version=version):
                with self.assertRaises(SkipFeature) as caught:
                    run(context(), version=version)
                reason = str(caught.exception)
                self.assertIn("binds", reason)
                self.assertIn("nothing to add", reason)

    def test_release_before_binding_suggests_upgrade(self):
        for version in ("0.5.9", "0.4.99"):
            with self.subTest(version=version):
                with self.assertRaises(SkipFeature) as caught:
                    run(context(), version=version)
                reason = str(caught.exception)
                self.assertIn("0.5.10", reason)

    def test_unknown_version_reminds_without_injecting(self):
        # A version we cannot parse must never become a flag the engine
        # may not understand — the reminder names the uncertainty.
        for version in (None, "unknown"):
            with self.subTest(version=version):
                with self.assertRaises(SkipFeature) as caught:
                    run(context(), version=version)
                self.assertIn("cannot determine", str(caught.exception))

    def test_user_disabled_auto_bind_is_respected(self):
        for value in ("0", "false", "OFF"):
            with self.subTest(value=value):
                ctx = context(**{AUTO_BIND_SWITCH: value})
                with self.assertRaises(SkipFeature) as caught:
                    run(ctx, version="0.5.18")
                reason = str(caught.exception)
                self.assertIn(AUTO_BIND_SWITCH, reason)
                self.assertIn("not re-enable", reason)

    def test_user_enabled_auto_bind_changes_nothing(self):
        # Explicitly on is the default; the reminder stays the same.
        ctx = context(**{AUTO_BIND_SWITCH: "1"})
        with self.assertRaises(SkipFeature) as caught:
            run(ctx, version="0.5.18")
        self.assertIn("auto-binds", str(caught.exception))


class TestVLLMAutoApply(unittest.TestCase):
    """vLLM is the one engine where NUMA binding needs a launch-time flag:
    --numa-bind exists since 0.19.2 but defaults off."""

    def test_injects_numa_bind_when_mechanism_is_complete(self):
        injection = run(vllm_context(), version="0.19.2")
        self.assertEqual(injection.argv, ("--numa-bind",))
        self.assertEqual(dict(injection.env), {})

    def test_newer_releases_still_inject(self):
        for version in ("0.19.3", "0.20.0", "1.0"):
            with self.subTest(version=version):
                injection = run(vllm_context(), version=version)
                self.assertEqual(injection.argv, ("--numa-bind",))

    def test_note_names_the_release_and_the_flag(self):
        injection = run(vllm_context(), version="0.19.2")
        self.assertIn("0.19.2", injection.note)
        self.assertIn("--numa-bind", injection.note)

    def test_happy_path_carries_no_warnings(self):
        injection = run(vllm_context(), version="0.19.2")
        self.assertEqual(injection.warnings, ())


class TestVLLMSkips(unittest.TestCase):
    def test_user_set_numa_bind_is_left_alone(self):
        ctx = vllm_context(argv=("vllm", "serve", "Qwen", "--numa-bind"))
        with self.assertRaises(SkipFeature) as caught:
            run(ctx, version="0.19.2")
        self.assertIn("--numa-bind", str(caught.exception))
        self.assertIn("already", str(caught.exception))

    def test_user_set_related_numa_flags_is_left_alone(self):
        for flag in ("--numa-bind-nodes", "--numa-bind-cpus"):
            with self.subTest(flag=flag):
                ctx = vllm_context(argv=("vllm", "serve", "Qwen", flag, "0"))
                with self.assertRaises(SkipFeature) as caught:
                    run(ctx, version="0.19.2")
                self.assertIn("already", str(caught.exception))

    def test_release_before_the_flag_suggests_upgrade(self):
        for version in ("0.19.1", "0.6.6", "0.9.0"):
            with self.subTest(version=version):
                with self.assertRaises(SkipFeature) as caught:
                    run(vllm_context(), version=version)
                self.assertIn("0.19.2", str(caught.exception))

    def test_unknown_version_reminds_without_injecting(self):
        # Never pass a flag an engine may not understand.
        for version in (None, "unknown"):
            with self.subTest(version=version):
                with self.assertRaises(SkipFeature) as caught:
                    run(vllm_context(), version=version)
                self.assertIn("cannot determine", str(caught.exception))

    def test_missing_numactl_skips(self):
        # vLLM's own probe ladder would degrade to no binding; injecting a
        # flag that cannot take effect is noise, so say why instead.
        with self.assertRaises(SkipFeature) as caught:
            run(vllm_context(), version="0.19.2", numactl=False)
        self.assertIn("numactl", str(caught.exception))

    def test_single_numa_node_skips(self):
        with self.assertRaises(SkipFeature) as caught:
            run(vllm_context(), version="0.19.2", nodes=1)
        self.assertIn("NUMA node", str(caught.exception))


class TestFeatureMetadata(unittest.TestCase):
    def test_declared_shape(self):
        feature = numa_affinity.FEATURE
        self.assertEqual(feature.name, "numa_affinity")
        self.assertEqual(feature.level, 2)
        self.assertEqual(feature.engines, frozenset({"sglang", "vllm"}))
        self.assertEqual(feature.switch, "IK_NUMA_AFFINITY")

    def test_level_two_means_never_on_by_default(self):
        from inference_kit import registry

        self.assertGreater(numa_affinity.FEATURE.level, registry.DEFAULT_LEVEL)


if __name__ == "__main__":
    unittest.main()
