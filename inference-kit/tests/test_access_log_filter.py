import unittest
from unittest import mock

from inference_kit.features import access_log_filter
from inference_kit.registry import Context, SkipFeature

ENDPOINTS_VAR = "IK_ACCESS_LOG_FILTER_ENDPOINTS"
SGLANG_FLAG = "--uvicorn-access-log-exclude-prefixes"
VLLM_FLAG = "--disable-access-log-for-endpoints"
VLLM_DISABLE_ALL_FLAG = "--disable-uvicorn-access-log"
VLLM_LOG_CONFIG_FLAG = "--log-config-file"
VLLM_LOG_CONFIG_ENV = "VLLM_LOGGING_CONFIG_PATH"


def context(engine="sglang", argv=None, **env):
    if argv is None:
        argv = {
            "sglang": ("sglang", "serve", "--model-path", "Qwen/Qwen3-8B"),
            "vllm": ("vllm", "serve", "Qwen/Qwen3-8B"),
        }[engine]
    return Context(engine=engine, argv=tuple(argv), env=env)


def run(ctx, version):
    """Plan with the engine version pinned, so tests describe dispatch, not
    whatever happens to be installed locally."""
    with mock.patch.object(access_log_filter, "installed_version", return_value=version):
        return access_log_filter.plan(ctx)


class TestFeatureMetadata(unittest.TestCase):
    def test_declared_shape(self):
        feature = access_log_filter.FEATURE
        self.assertEqual(feature.name, "access_log_filter")
        self.assertEqual(feature.level, 1)
        self.assertEqual(feature.engines, frozenset({"sglang", "vllm"}))
        self.assertEqual(feature.switch, "IK_ACCESS_LOG_FILTER")


class TestEndpointList(unittest.TestCase):
    def test_unset_list_skips(self):
        # Level 1 must not silently swallow access logs: with nothing
        # configured there is nothing to filter, and the Summary says so.
        with self.assertRaises(SkipFeature) as caught:
            run(context(), version="0.5.8")
        self.assertIn(ENDPOINTS_VAR, str(caught.exception))

    def test_blank_list_skips(self):
        for raw in ("", "   ", ",", " , , "):
            with self.subTest(raw=raw), self.assertRaises(SkipFeature):
                run(context(**{ENDPOINTS_VAR: raw}), version="0.5.8")

    def test_entries_are_trimmed_deduplicated_and_ordered(self):
        ctx = context(**{ENDPOINTS_VAR: " /health , /metrics ,, /health "})
        injection = run(ctx, version="0.5.8")
        self.assertEqual(injection.argv, (SGLANG_FLAG, "/health", "/metrics"))

    def test_entries_without_leading_slash_are_dropped_with_a_warning(self):
        ctx = context(**{ENDPOINTS_VAR: "health,/metrics"})
        injection = run(ctx, version="0.5.8")
        self.assertEqual(injection.argv, (SGLANG_FLAG, "/metrics"))
        self.assertTrue(any("health" in w for w in injection.warnings))

    def test_list_of_only_invalid_entries_skips(self):
        ctx = context(**{ENDPOINTS_VAR: "health,metrics"})
        with self.assertRaises(SkipFeature) as caught:
            run(ctx, version="0.5.8")
        self.assertIn("health", str(caught.exception))

    def test_glob_entries_pass_through_with_a_warning(self):
        # Neither engine understands wildcards; passing one through would
        # filter nothing while the Summary claimed it did.
        ctx = context(**{ENDPOINTS_VAR: "/v1/*"})
        injection = run(ctx, version="0.5.8")
        self.assertEqual(injection.argv, (SGLANG_FLAG, "/v1/*"))
        self.assertTrue(any("glob" in w or "wildcard" in w for w in injection.warnings))

    def test_happy_path_carries_no_warnings(self):
        ctx = context(**{ENDPOINTS_VAR: "/health,/metrics"})
        self.assertEqual(run(ctx, version="0.5.8").warnings, ())


class TestSGLang(unittest.TestCase):
    def test_injects_one_token_per_path(self):
        ctx = context(**{ENDPOINTS_VAR: "/health,/metrics"})
        injection = run(ctx, version="0.5.8")
        self.assertEqual(injection.argv, (SGLANG_FLAG, "/health", "/metrics"))
        self.assertEqual(dict(injection.env), {})

    def test_newer_releases_still_inject(self):
        for version in ("0.5.9", "0.5.23", "1.0.0"):
            with self.subTest(version=version):
                ctx = context(**{ENDPOINTS_VAR: "/health"})
                self.assertEqual(run(ctx, version=version).argv, (SGLANG_FLAG, "/health"))

    def test_note_names_the_prefix_semantics(self):
        ctx = context(**{ENDPOINTS_VAR: "/health"})
        self.assertIn("prefix", run(ctx, version="0.5.8").note)

    def test_root_path_warns_that_it_silences_everything(self):
        # Prefix matching makes "/" a catch-all; the user should learn that
        # from the Summary, not from an empty access log.
        ctx = context(**{ENDPOINTS_VAR: "/,/health"})
        injection = run(ctx, version="0.5.8")
        self.assertEqual(injection.argv, (SGLANG_FLAG, "/", "/health"))
        self.assertTrue(any("every" in w for w in injection.warnings))

    def test_release_before_the_flag_suggests_upgrade(self):
        for version in ("0.5.7", "0.5.0", "0.4.99"):
            with self.subTest(version=version):
                ctx = context(**{ENDPOINTS_VAR: "/health"})
                with self.assertRaises(SkipFeature) as caught:
                    run(ctx, version=version)
                self.assertIn("0.5.8", str(caught.exception))

    def test_unknown_version_skips_without_injecting(self):
        for version in (None, "unknown"):
            with self.subTest(version=version):
                ctx = context(**{ENDPOINTS_VAR: "/health"})
                with self.assertRaises(SkipFeature) as caught:
                    run(ctx, version=version)
                self.assertIn("cannot determine", str(caught.exception))

    def test_user_set_flag_is_left_alone(self):
        for argv in (
            ("sglang", "serve", SGLANG_FLAG, "/health"),
            ("sglang", "serve", f"{SGLANG_FLAG}=/health"),
        ):
            with self.subTest(argv=argv):
                ctx = context(argv=argv, **{ENDPOINTS_VAR: "/health"})
                with self.assertRaises(SkipFeature) as caught:
                    run(ctx, version="0.5.8")
                self.assertIn(SGLANG_FLAG, str(caught.exception))
                self.assertIn("already", str(caught.exception))


class TestVLLM(unittest.TestCase):
    def test_injects_one_comma_separated_string(self):
        ctx = context("vllm", **{ENDPOINTS_VAR: "/health,/metrics"})
        injection = run(ctx, version="0.16.0")
        self.assertEqual(injection.argv, (VLLM_FLAG, "/health,/metrics"))
        self.assertEqual(dict(injection.env), {})

    def test_newer_releases_still_inject(self):
        for version in ("0.16.1", "0.20.2", "0.35.0"):
            with self.subTest(version=version):
                ctx = context("vllm", **{ENDPOINTS_VAR: "/health"})
                self.assertEqual(run(ctx, version=version).argv, (VLLM_FLAG, "/health"))

    def test_note_names_the_exact_match_semantics(self):
        ctx = context("vllm", **{ENDPOINTS_VAR: "/health"})
        self.assertIn("exact", run(ctx, version="0.16.0").note)

    def test_release_before_the_flag_suggests_upgrade(self):
        for version in ("0.15.1", "0.15.0", "0.9.0"):
            with self.subTest(version=version):
                ctx = context("vllm", **{ENDPOINTS_VAR: "/health"})
                with self.assertRaises(SkipFeature) as caught:
                    run(ctx, version=version)
                self.assertIn("0.16.0", str(caught.exception))

    def test_unknown_version_skips_without_injecting(self):
        for version in (None, "unknown"):
            with self.subTest(version=version):
                ctx = context("vllm", **{ENDPOINTS_VAR: "/health"})
                with self.assertRaises(SkipFeature) as caught:
                    run(ctx, version=version)
                self.assertIn("cannot determine", str(caught.exception))

    def test_user_set_flag_is_left_alone(self):
        for argv in (
            ("vllm", "serve", VLLM_FLAG, "/health"),
            ("vllm", "serve", f"{VLLM_FLAG}=/health"),
        ):
            with self.subTest(argv=argv):
                ctx = context("vllm", argv=argv, **{ENDPOINTS_VAR: "/health"})
                with self.assertRaises(SkipFeature) as caught:
                    run(ctx, version="0.16.0")
                self.assertIn(VLLM_FLAG, str(caught.exception))
                self.assertIn("already", str(caught.exception))

    def test_user_disabled_all_access_logs_is_left_alone(self):
        ctx = context(
            "vllm",
            argv=("vllm", "serve", VLLM_DISABLE_ALL_FLAG),
            **{ENDPOINTS_VAR: "/health"},
        )
        with self.assertRaises(SkipFeature) as caught:
            run(ctx, version="0.16.0")
        self.assertIn(VLLM_DISABLE_ALL_FLAG, str(caught.exception))


class TestBoundaryPrereleases(unittest.TestCase):
    """A pre-release of the cycle that introduced the flag may predate the
    merge. Handing it the flag would abort engine startup, so the boundary
    cycle is only trusted once it is final."""

    def test_sglang_boundary_prerelease_skips(self):
        for version in ("0.5.8rc1", "0.5.8.dev1", "0.5.8+local"):
            with self.subTest(version=version):
                ctx = context(**{ENDPOINTS_VAR: "/health"})
                with self.assertRaises(SkipFeature) as caught:
                    run(ctx, version=version)
                self.assertIn("0.5.8", str(caught.exception))

    def test_sglang_later_prerelease_injects(self):
        for version in ("0.5.9rc1", "0.5.23.dev3"):
            with self.subTest(version=version):
                ctx = context(**{ENDPOINTS_VAR: "/health"})
                self.assertEqual(run(ctx, version=version).argv, (SGLANG_FLAG, "/health"))

    def test_vllm_boundary_prerelease_skips(self):
        for version in ("0.16.0rc1", "0.16.0.dev1", "0.16.0+local"):
            with self.subTest(version=version):
                ctx = context("vllm", **{ENDPOINTS_VAR: "/health"})
                with self.assertRaises(SkipFeature) as caught:
                    run(ctx, version=version)
                self.assertIn("0.16.0", str(caught.exception))

    def test_vllm_later_prerelease_injects(self):
        for version in ("0.16.1rc1", "0.20.2+local"):
            with self.subTest(version=version):
                ctx = context("vllm", **{ENDPOINTS_VAR: "/health"})
                self.assertEqual(run(ctx, version=version).argv, (VLLM_FLAG, "/health"))

    def test_post_release_of_the_boundary_cycle_injects(self):
        # A post-release is cut from the released X.Y.Z, so it certainly
        # carries the flag; skipping it would be a false "pre-release".
        for engine, version, flag in (
            ("sglang", "0.5.8.post1", SGLANG_FLAG),
            ("vllm", "0.16.0.post1", VLLM_FLAG),
        ):
            with self.subTest(engine=engine):
                ctx = context(engine, **{ENDPOINTS_VAR: "/health"})
                self.assertEqual(run(ctx, version=version).argv, (flag, "/health"))


class TestVLLMLogConfigPrecedence(unittest.TestCase):
    """vLLM builds its uvicorn log config from a logging-config file first and
    only falls back to --disable-access-log-for-endpoints. Injecting the flag
    next to a config file would report a filter that never runs."""

    def test_user_log_config_file_flag_skips(self):
        for argv in (
            ("vllm", "serve", VLLM_LOG_CONFIG_FLAG, "/tmp/log.json"),
            ("vllm", "serve", f"{VLLM_LOG_CONFIG_FLAG}=/tmp/log.json"),
        ):
            with self.subTest(argv=argv):
                ctx = context("vllm", argv=argv, **{ENDPOINTS_VAR: "/health"})
                with self.assertRaises(SkipFeature) as caught:
                    run(ctx, version="0.16.0")
                self.assertIn(VLLM_LOG_CONFIG_FLAG, str(caught.exception))

    def test_logging_config_path_env_skips(self):
        # vLLM defaults --log-config-file to VLLM_LOGGING_CONFIG_PATH, so the
        # env var alone is enough to shadow the flag this feature injects.
        ctx = context(
            "vllm",
            **{
                ENDPOINTS_VAR: "/health",
                VLLM_LOG_CONFIG_ENV: "/tmp/log.json",
            },
        )
        with self.assertRaises(SkipFeature) as caught:
            run(ctx, version="0.16.0")
        self.assertIn(VLLM_LOG_CONFIG_ENV, str(caught.exception))

    def test_sglang_is_unaffected(self):
        ctx = context(**{ENDPOINTS_VAR: "/health", VLLM_LOG_CONFIG_ENV: "/tmp/x.json"})
        self.assertEqual(run(ctx, version="0.5.8").argv, (SGLANG_FLAG, "/health"))


class TestVersionProbe(unittest.TestCase):
    def test_version_is_probed_once(self):
        ctx = context(**{ENDPOINTS_VAR: "/health"})
        with mock.patch.object(
            access_log_filter, "installed_version", return_value="0.5.8"
        ) as probe:
            access_log_filter.plan(ctx)
        self.assertEqual(probe.call_count, 1)


if __name__ == "__main__":
    unittest.main()
