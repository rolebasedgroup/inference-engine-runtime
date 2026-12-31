import sys
import types
import unittest
from unittest import mock

from inference_kit import registry, runtime
from inference_kit.features._observability import trace_require_header as trh


def ctx_env(env):
    return registry.Context(engine="sglang", argv=(), env=env)


def make_fake_trace_module():
    """A stand-in for sglang.srt.observability.trace.

    The constructor contract mirrors the real source
    (sglang/srt/observability/trace.py): the disabled path only sets rid /
    trace_level / tracing_enable and returns; the enabled path initialises
    the full span-producing state.
    """
    mod = types.ModuleType("sglang.srt.observability.trace")
    mod.opentelemetry_initialized = True
    mod.global_trace_modules = None
    mod._level = 3
    mod.get_global_trace_level = lambda: mod._level

    class TraceReqContext:
        def __init__(
            self,
            rid,
            bootstrap_room=None,
            role="unified",
            module_name="",
            external_trace_header=None,
            trace_level=None,
        ):
            self.rid = str(rid)
            self.trace_level = (
                trace_level if trace_level is not None else mod.get_global_trace_level()
            )
            self.tracing_enable = mod.opentelemetry_initialized and self.trace_level > 0
            if (
                module_name
                and mod.global_trace_modules is not None
                and module_name not in mod.global_trace_modules
            ):
                self.tracing_enable = False
            if not self.tracing_enable:
                return
            self.external_trace_header = external_trace_header
            self.events_cache = []
            self.started = False

        def trace_req_start(self):
            if not self.tracing_enable:
                return
            self.started = True

    mod.TraceReqContext = TraceReqContext
    return mod


def make_fake_async_module(trace_mod):
    """A stand-in for sglang.srt.observability.trace_async.

    The real async constructor buffers an "init" op to the exporter process
    when tracing is enabled; the disabled path buffers nothing.
    """
    mod = types.ModuleType("sglang.srt.observability.trace_async")
    mod._trace_mod = trace_mod

    class TraceReqContextAsync:
        def __init__(
            self,
            rid,
            bootstrap_room=None,
            role="unified",
            module_name="",
            external_trace_header=None,
        ):
            self.rid = str(rid)
            self.trace_level = trace_mod.get_global_trace_level()
            self.tracing_enable = trace_mod.opentelemetry_initialized and self.trace_level > 0
            if not self.tracing_enable:
                return
            self._operations = [
                {
                    "type": "init",
                    "init_args": {
                        "rid": self.rid,
                        "external_trace_header": external_trace_header,
                    },
                }
            ]

    mod.TraceReqContextAsync = TraceReqContextAsync
    return mod


def install_fake_sglang(test, with_async=True):
    trace_mod = make_fake_trace_module()
    modules = {
        "sglang": types.ModuleType("sglang"),
        "sglang.srt": types.ModuleType("sglang.srt"),
        "sglang.srt.observability": types.ModuleType("sglang.srt.observability"),
        "sglang.srt.observability.trace": trace_mod,
    }
    async_mod = None
    if with_async:
        async_mod = make_fake_async_module(trace_mod)
        modules["sglang.srt.observability.trace_async"] = async_mod
    else:
        # A None entry makes the import raise ImportError, as if the module were absent.
        modules["sglang.srt.observability.trace_async"] = None
    patcher = mock.patch.dict(sys.modules, modules)
    patcher.start()
    test.addCleanup(patcher.stop)
    return trace_mod, async_mod


HEADER = {"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"}


class TestApply(unittest.TestCase):
    def test_missing_sglang_reports_not_applied(self):
        with mock.patch.dict(sys.modules, {"sglang.srt.observability.trace": None}):
            result = trh.apply(ctx_env({}))
        self.assertFalse(result.applied)
        self.assertIn("sglang", result.note)

    def test_apply_patches_both_contexts(self):
        trace_mod, async_mod = install_fake_sglang(self)
        result = trh.apply(ctx_env({}))
        self.assertTrue(result.applied)
        self.assertTrue(
            getattr(trace_mod.TraceReqContext.__init__, "_ik_trace_require_header", False)
        )
        self.assertTrue(
            getattr(async_mod.TraceReqContextAsync.__init__, "_ik_trace_require_header", False)
        )

    def test_apply_is_idempotent(self):
        trace_mod, async_mod = install_fake_sglang(self)
        first = trh.apply(ctx_env({}))
        sync_wrapper = trace_mod.TraceReqContext.__init__
        async_wrapper = async_mod.TraceReqContextAsync.__init__
        second = trh.apply(ctx_env({}))
        self.assertTrue(first.applied)
        self.assertTrue(second.applied)
        self.assertIn("already applied", second.note)
        self.assertIs(trace_mod.TraceReqContext.__init__, sync_wrapper)
        self.assertIs(async_mod.TraceReqContextAsync.__init__, async_wrapper)

    def test_async_absent_patches_sync_with_warning(self):
        trace_mod, _ = install_fake_sglang(self, with_async=False)
        result = trh.apply(ctx_env({}))
        self.assertTrue(result.applied)
        self.assertTrue(
            getattr(trace_mod.TraceReqContext.__init__, "_ik_trace_require_header", False)
        )
        self.assertTrue(any("TraceReqContextAsync" in w for w in result.warnings))

    def test_sync_signature_mismatch_reports_not_applied(self):
        trace_mod, async_mod = install_fake_sglang(self)

        class NoHeaderParam:
            def __init__(self, rid):
                self.rid = rid

        trace_mod.TraceReqContext = NoHeaderParam
        result = trh.apply(ctx_env({}))
        self.assertFalse(result.applied)
        self.assertFalse(
            getattr(async_mod.TraceReqContextAsync.__init__, "_ik_trace_require_header", False)
        )

    def test_async_signature_mismatch_patches_nothing(self):
        trace_mod, async_mod = install_fake_sglang(self)

        class NoHeaderParam:
            def __init__(self, rid):
                self.rid = rid

        async_mod.TraceReqContextAsync = NoHeaderParam
        result = trh.apply(ctx_env({}))
        self.assertFalse(result.applied)
        self.assertFalse(
            getattr(trace_mod.TraceReqContext.__init__, "_ik_trace_require_header", False)
        )

    def test_missing_sync_class_reports_not_applied(self):
        trace_mod, _ = install_fake_sglang(self)
        del trace_mod.TraceReqContext
        result = trh.apply(ctx_env({}))
        self.assertFalse(result.applied)


class TestSyncGate(unittest.TestCase):
    def setUp(self):
        self.trace_mod, self.async_mod = install_fake_sglang(self)
        result = trh.apply(ctx_env({}))
        assert result.applied, result.note

    def test_no_header_disables_tracing(self):
        ctx = self.trace_mod.TraceReqContext("r1")
        self.assertFalse(ctx.tracing_enable)
        ctx.trace_req_start()
        self.assertFalse(getattr(ctx, "started", False))

    def test_empty_header_dict_disables_tracing(self):
        ctx = self.trace_mod.TraceReqContext("r1", external_trace_header={})
        self.assertFalse(ctx.tracing_enable)

    def test_tracestate_only_disables_tracing(self):
        ctx = self.trace_mod.TraceReqContext("r1", external_trace_header={"tracestate": "vendor=x"})
        self.assertFalse(ctx.tracing_enable)

    def test_traceparent_header_keeps_tracing(self):
        ctx = self.trace_mod.TraceReqContext("r1", external_trace_header=HEADER)
        self.assertTrue(ctx.tracing_enable)
        ctx.trace_req_start()
        self.assertTrue(ctx.started)

    def test_flags_00_header_still_constructs_normally(self):
        header = {"traceparent": HEADER["traceparent"][:-2] + "00"}
        ctx = self.trace_mod.TraceReqContext("r1", external_trace_header=header)
        self.assertTrue(ctx.tracing_enable)

    def test_positional_header_is_seen(self):
        enabled = self.trace_mod.TraceReqContext("r1", None, "unified", "", HEADER)
        disabled = self.trace_mod.TraceReqContext("r1", None, "unified", "", None)
        self.assertTrue(enabled.tracing_enable)
        self.assertFalse(disabled.tracing_enable)

    def test_gated_context_matches_native_disabled_shape(self):
        self.trace_mod.opentelemetry_initialized = False
        native = self.trace_mod.TraceReqContext("r1")
        self.trace_mod.opentelemetry_initialized = True
        gated = self.trace_mod.TraceReqContext("r1")
        self.assertEqual(vars(gated), vars(native))

    def test_explicit_trace_level_preserved_when_gated(self):
        ctx = self.trace_mod.TraceReqContext("r1", trace_level=2)
        self.assertFalse(ctx.tracing_enable)
        self.assertEqual(ctx.trace_level, 2)

    def test_otel_uninitialized_stays_disabled_with_header(self):
        self.trace_mod.opentelemetry_initialized = False
        ctx = self.trace_mod.TraceReqContext("r1", external_trace_header=HEADER)
        self.assertFalse(ctx.tracing_enable)

    def test_trace_level_zero_stays_disabled_with_header(self):
        self.trace_mod._level = 0
        ctx = self.trace_mod.TraceReqContext("r1", external_trace_header=HEADER)
        self.assertFalse(ctx.tracing_enable)


class TestAsyncGate(unittest.TestCase):
    def setUp(self):
        self.trace_mod, self.async_mod = install_fake_sglang(self)
        result = trh.apply(ctx_env({}))
        assert result.applied, result.note

    def test_no_header_buffers_nothing_for_the_exporter(self):
        ctx = self.async_mod.TraceReqContextAsync("r1")
        self.assertFalse(ctx.tracing_enable)
        self.assertFalse(hasattr(ctx, "_operations"))

    def test_traceparent_header_keeps_the_init_op(self):
        ctx = self.async_mod.TraceReqContextAsync("r1", external_trace_header=HEADER)
        self.assertTrue(ctx.tracing_enable)
        self.assertEqual(ctx._operations[0]["type"], "init")

    def test_gated_context_matches_native_disabled_shape(self):
        self.trace_mod.opentelemetry_initialized = False
        native = self.async_mod.TraceReqContextAsync("r1")
        self.trace_mod.opentelemetry_initialized = True
        gated = self.async_mod.TraceReqContextAsync("r1")
        self.assertEqual(vars(gated), vars(native))


class TestKeepInternal(unittest.TestCase):
    """IK_TRACE_REQUIRE_HEADER_KEEP_INTERNAL=1: engine-internal contexts
    (mooncake/hicache, module_name set and != "request") keep native
    tracing; the request path stays gated."""

    KEEP = "IK_TRACE_REQUIRE_HEADER_KEEP_INTERNAL"

    def setUp(self):
        self.trace_mod, self.async_mod = install_fake_sglang(self)

    def apply_keep(self):
        result = trh.apply(ctx_env({self.KEEP: "1"}))
        assert result.applied, result.note
        return result

    def test_mooncake_module_keeps_native_tracing(self):
        self.apply_keep()
        ctx = self.trace_mod.TraceReqContext("0xroom", role="Sender", module_name="mooncake")
        self.assertTrue(ctx.tracing_enable)
        ctx.trace_req_start()
        self.assertTrue(ctx.started)

    def test_hicache_module_keeps_native_tracing(self):
        self.apply_keep()
        ctx = self.trace_mod.TraceReqContext("r1", role="hicache", module_name="hicache")
        self.assertTrue(ctx.tracing_enable)

    def test_request_module_still_gated(self):
        self.apply_keep()
        ctx = self.trace_mod.TraceReqContext("r1", module_name="request")
        self.assertFalse(ctx.tracing_enable)

    def test_empty_module_name_still_gated(self):
        self.apply_keep()
        ctx = self.trace_mod.TraceReqContext("r1")
        self.assertFalse(ctx.tracing_enable)

    def test_positional_module_name_is_seen(self):
        self.apply_keep()
        ctx = self.trace_mod.TraceReqContext("0xroom", None, "Sender", "mooncake")
        self.assertTrue(ctx.tracing_enable)

    def test_marked_request_unaffected(self):
        self.apply_keep()
        ctx = self.trace_mod.TraceReqContext(
            "r1", module_name="request", external_trace_header=HEADER
        )
        self.assertTrue(ctx.tracing_enable)

    def test_async_internal_module_keeps_init_op(self):
        self.apply_keep()
        ctx = self.async_mod.TraceReqContextAsync("0xroom", module_name="mooncake")
        self.assertTrue(ctx.tracing_enable)
        self.assertEqual(ctx._operations[0]["type"], "init")

    def test_async_request_module_still_gated(self):
        self.apply_keep()
        ctx = self.async_mod.TraceReqContextAsync("r1", module_name="request")
        self.assertFalse(ctx.tracing_enable)
        self.assertFalse(hasattr(ctx, "_operations"))

    def test_default_gates_internal_modules(self):
        result = trh.apply(ctx_env({}))
        self.assertTrue(result.applied)
        ctx = self.trace_mod.TraceReqContext("0xroom", module_name="mooncake")
        self.assertFalse(ctx.tracing_enable)

    def test_missing_module_param_reports_not_applied_when_keep_set(self):
        class NoModuleParam:
            def __init__(self, rid, external_trace_header=None, trace_level=None):
                self.rid = rid

        self.trace_mod.TraceReqContext = NoModuleParam
        result = trh.apply(ctx_env({self.KEEP: "1"}))
        self.assertFalse(result.applied)
        self.assertIn("module_name", result.note)
        self.assertFalse(
            getattr(
                self.async_mod.TraceReqContextAsync.__init__,
                "_ik_trace_require_header",
                False,
            )
        )

    def test_missing_module_param_ok_when_keep_unset(self):
        class NoModuleParam:
            def __init__(self, rid, external_trace_header=None, trace_level=None):
                self.rid = rid

        self.trace_mod.TraceReqContext = NoModuleParam
        result = trh.apply(ctx_env({}))
        self.assertTrue(result.applied)

    def test_note_and_warning_describe_internal_keep(self):
        result = self.apply_keep()
        self.assertIn("internal", result.note)
        self.assertTrue(any("internal" in w for w in result.warnings))

    def test_runtime_env_propagates_keep(self):
        report = runtime.apply_all(
            "sglang",
            env={
                "IK_WRAPPED": "1",
                "IK_OBSERVABILITY": "1",
                "IK_TRACE": "1",
                self.KEEP: "1",
            },
        )
        outcome = next(o for o in report.outcomes if o.feature.name == "observability")
        self.assertTrue(outcome.applied)
        self.assertIn("trace_require_header", outcome.note)
        ctx = self.trace_mod.TraceReqContext("0xroom", module_name="mooncake")
        self.assertTrue(ctx.tracing_enable)


if __name__ == "__main__":
    unittest.main()
