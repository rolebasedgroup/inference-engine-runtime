import sys
import types
import unittest
from unittest import mock

from inference_kit import registry
from inference_kit.features._observability import trace_sampler as ts


def ctx_env(env):
    return registry.Context(engine="sglang", argv=(), env=env)


def _real_sdk_available():
    try:
        import opentelemetry.sdk.trace  # noqa: F401

        return True
    except ImportError:
        return False


def make_fake_otel():
    """A stand-in for opentelemetry.sdk.trace.

    Contract mirrors the real SDK: TracerProvider(sampler=None, ...) falls
    back to ParentBased(ALWAYS_ON) internally; an explicit sampler is
    respected. The sampling module provides ParentBased(root=...) and
    TraceIdRatioBased(ratio).
    """
    sdk = types.ModuleType("opentelemetry.sdk.trace")
    sampling = types.ModuleType("opentelemetry.sdk.trace.sampling")

    class TraceIdRatioBased:
        def __init__(self, ratio):
            self.ratio = ratio

    class ParentBased:
        def __init__(self, root=None):
            self.root = root

    sampling.TraceIdRatioBased = TraceIdRatioBased
    sampling.ParentBased = ParentBased

    class TracerProvider:
        def __init__(
            self,
            sampler=None,
            resource=None,
            shutdown_on_exit=True,
            id_generator=None,
        ):
            self.sampler = sampler if sampler is not None else "DEFAULT_PARENTBASED_ALWAYS_ON"

    sdk.TracerProvider = TracerProvider
    return sdk, sampling


def install_fake_otel(test):
    sdk, sampling = make_fake_otel()
    modules = {
        "opentelemetry": types.ModuleType("opentelemetry"),
        "opentelemetry.sdk": types.ModuleType("opentelemetry.sdk"),
        "opentelemetry.sdk.trace": sdk,
        "opentelemetry.sdk.trace.sampling": sampling,
    }
    patcher = mock.patch.dict(sys.modules, modules)
    patcher.start()
    test.addCleanup(patcher.stop)
    return sdk, sampling


class TestApply(unittest.TestCase):
    def test_missing_otel_reports_not_applied(self):
        with mock.patch.dict(sys.modules, {"opentelemetry.sdk.trace": None}):
            result = ts.apply(ctx_env({}))
        self.assertFalse(result.applied)
        self.assertIn("opentelemetry", result.note)

    def test_invalid_ratio_reports_not_applied(self):
        for bad in ("abc", "1.5", "-0.1"):
            install_fake_otel(self)
            result = ts.apply(ctx_env({"IK_TRACE_SAMPLER_ARG": bad}))
            self.assertFalse(result.applied, bad)
            self.assertIn("IK_TRACE_SAMPLER_ARG", result.note)

    def test_empty_ratio_means_default(self):
        sdk, sampling = install_fake_otel(self)
        result = ts.apply(ctx_env({"IK_TRACE_SAMPLER_ARG": ""}))
        self.assertTrue(result.applied)
        provider = sdk.TracerProvider()
        self.assertEqual(provider.sampler.root.ratio, 0.1)

    def test_default_ratio_is_0_1(self):
        sdk, sampling = install_fake_otel(self)
        result = ts.apply(ctx_env({}))
        self.assertTrue(result.applied)
        provider = sdk.TracerProvider()
        self.assertIsInstance(provider.sampler, sampling.ParentBased)
        self.assertEqual(provider.sampler.root.ratio, 0.1)

    def test_custom_ratio(self):
        sdk, sampling = install_fake_otel(self)
        result = ts.apply(ctx_env({"IK_TRACE_SAMPLER_ARG": "0.25"}))
        self.assertTrue(result.applied)
        provider = sdk.TracerProvider()
        self.assertEqual(provider.sampler.root.ratio, 0.25)

    def test_zero_ratio_allowed(self):
        sdk, sampling = install_fake_otel(self)
        result = ts.apply(ctx_env({"IK_TRACE_SAMPLER_ARG": "0"}))
        self.assertTrue(result.applied)
        provider = sdk.TracerProvider()
        self.assertEqual(provider.sampler.root.ratio, 0.0)

    def test_apply_is_idempotent(self):
        sdk, _ = install_fake_otel(self)
        first = ts.apply(ctx_env({}))
        wrapper = sdk.TracerProvider.__init__
        second = ts.apply(ctx_env({}))
        self.assertTrue(first.applied)
        self.assertTrue(second.applied)
        self.assertIn("already applied", second.note)
        self.assertIs(sdk.TracerProvider.__init__, wrapper)

    def test_missing_sampler_param_reports_not_applied(self):
        sdk, _ = install_fake_otel(self)

        class NoSamplerParam:
            def __init__(self, resource=None):
                self.sampler = "NATIVE"

        sdk.TracerProvider = NoSamplerParam
        result = ts.apply(ctx_env({}))
        self.assertFalse(result.applied)
        self.assertIn("sampler", result.note)


class TestInjection(unittest.TestCase):
    def setUp(self):
        self.sdk, self.sampling = install_fake_otel(self)
        self.result = ts.apply(ctx_env({}))
        assert self.result.applied, self.result.note

    def test_default_provider_gets_parentbased_ratio(self):
        provider = self.sdk.TracerProvider()
        self.assertIsInstance(provider.sampler, self.sampling.ParentBased)
        self.assertIsInstance(provider.sampler.root, self.sampling.TraceIdRatioBased)

    def test_explicit_kwarg_sampler_respected(self):
        explicit = object()
        provider = self.sdk.TracerProvider(sampler=explicit)
        self.assertIs(provider.sampler, explicit)

    def test_positional_sampler_respected(self):
        explicit = object()
        provider = self.sdk.TracerProvider(explicit)
        self.assertIs(provider.sampler, explicit)

    def test_other_kwargs_pass_through(self):
        marker = object()
        provider = self.sdk.TracerProvider(resource=marker, shutdown_on_exit=False)
        self.assertIsInstance(provider.sampler, self.sampling.ParentBased)

    def test_note_mentions_ratio_and_parent_flags(self):
        self.assertIn("0.1", self.result.note)


@unittest.skipUnless(_real_sdk_available(), "opentelemetry-sdk not installed")
class TestRealSDKIntegration(unittest.TestCase):
    def setUp(self):
        # The real SDK modules are in sys.modules; apply patches them
        # directly, restored after the test.
        import opentelemetry.sdk.trace as sdk

        self.sdk = sdk
        self.original_init = sdk.TracerProvider.__init__
        self.addCleanup(self._restore)
        result = ts.apply(ctx_env({"IK_TRACE_SAMPLER_ARG": "0.1"}))
        assert result.applied, result.note

    def _restore(self):
        self.sdk.TracerProvider.__init__ = self.original_init

    def test_provider_sampler_is_parentbased_ratio(self):
        from opentelemetry.sdk.trace.sampling import ParentBased

        provider = self.sdk.TracerProvider()
        self.assertIsInstance(provider.sampler, ParentBased)
        desc = provider.sampler.get_description()
        self.assertIn("TraceIdRatioBased", desc)
        self.assertIn("0.1", desc)

    def test_remote_sampled_parent_is_sampled(self):
        from opentelemetry.sdk.trace.sampling import Decision
        from opentelemetry.trace import (
            NonRecordingSpan,
            SpanContext,
            TraceFlags,
            set_span_in_context,
        )

        provider = self.sdk.TracerProvider()
        remote = SpanContext(
            trace_id=0x4BF92F3577B34DA6A3CE929D0E0E4736,
            span_id=0x00F067AA0BA902B7,
            is_remote=True,
            trace_flags=TraceFlags(0x01),
        )
        ctx = set_span_in_context(NonRecordingSpan(remote))
        result = provider.sampler.should_sample(ctx, remote.trace_id, "POST /v1/chat/completions")
        self.assertEqual(result.decision, Decision.RECORD_AND_SAMPLE)

    def test_remote_unsampled_parent_is_dropped(self):
        from opentelemetry.sdk.trace.sampling import Decision
        from opentelemetry.trace import (
            NonRecordingSpan,
            SpanContext,
            TraceFlags,
            set_span_in_context,
        )

        provider = self.sdk.TracerProvider()
        remote = SpanContext(
            trace_id=0x4BF92F3577B34DA6A3CE929D0E0E4736,
            span_id=0x00F067AA0BA902B7,
            is_remote=True,
            trace_flags=TraceFlags(0x00),
        )
        ctx = set_span_in_context(NonRecordingSpan(remote))
        result = provider.sampler.should_sample(ctx, remote.trace_id, "POST /v1/chat/completions")
        self.assertEqual(result.decision, Decision.DROP)

    def test_explicit_sampler_still_respected(self):
        from opentelemetry.sdk.trace.sampling import ALWAYS_ON

        provider = self.sdk.TracerProvider(sampler=ALWAYS_ON)
        self.assertIs(provider.sampler, ALWAYS_ON)


if __name__ == "__main__":
    unittest.main()
