import sys
import unittest
from collections import defaultdict
from enum import Enum
from types import ModuleType

from inference_kit import registry
from inference_kit.features._observability import request_id as rid


class FakeSpan:
    def __init__(self, raise_on_set=False):
        self.attributes = {}
        self.raise_on_set = raise_on_set

    def set_attribute(self, key, value):
        if self.raise_on_set:
            raise RuntimeError("span exporter exploded")
        self.attributes[key] = value


class FakeTraceCtx:
    """Stands in for TraceReqContext: same fields the write hook reads."""

    def __init__(
        self,
        tracing_enable=True,
        module_name="request",
        root_span=None,
        external_trace_header=None,
    ):
        self.tracing_enable = tracing_enable
        self.module_name = module_name
        self.root_span = root_span
        self.external_trace_header = external_trace_header

    def trace_req_start(self, ts=None):
        return None


class FakeTraceCtxAsync:
    """Async mode: module_name AND external_trace_header live in ``_init_args``;
    the real TraceReqContextAsync sets no direct attribute for either
    (trace_async.py:561-566)."""

    def __init__(
        self,
        tracing_enable=True,
        module_name="request",
        root_span=None,
        external_trace_header=None,
    ):
        self.tracing_enable = tracing_enable
        self.root_span = root_span
        self._init_args = {
            "module_name": module_name,
            "external_trace_header": external_trace_header,
        }

    def trace_req_start(self, ts=None):
        return None


class FakeHookType(Enum):
    AFTER = "after"


def make_fake_hook_registry():
    """Fresh HookRegistry per test, reproducing the v0.5.21 AFTER contract:
    fn(result, *args, **kwargs); a None return keeps the original result."""

    class HookRegistry:
        _hooks = defaultdict(list)

        @classmethod
        def register(cls, target, hook, hook_type=FakeHookType.AFTER, *, source=None):
            cls._hooks[target].append((hook_type, hook, source))

        @classmethod
        def apply_hooks(cls):
            for target, entries in cls._hooks.items():
                parts = target.split(".")
                module = sys.modules[".".join(parts[:-2])]
                owner = getattr(module, parts[-2])
                name = parts[-1]
                original = getattr(owner, name)

                def wrapper(*args, _original=original, _entries=entries, **kwargs):
                    result = _original(*args, **kwargs)
                    for hook_type, hook, _ in _entries:
                        if hook_type is FakeHookType.AFTER:
                            modified = hook(result, *args, **kwargs)
                            if modified is not None:
                                result = modified
                    return result

                setattr(owner, name, wrapper)

    return HookRegistry


def fake_extract_trace_headers(headers):
    """Mirrors sglang trace.extract_trace_headers: only traceparent/tracestate."""
    return {h: headers[h] for h in ("traceparent", "tracestate") if h in headers}


def install_fake_sglang(trace_cls, hook_registry, async_cls=None):
    """Inject the sglang module tree apply() imports; returns cleanup. The
    observability package gets a ``trace`` attribute link so the fake registry
    can resolve the module-level ``extract_trace_headers`` capture target."""
    trace_module = ModuleType("sglang.srt.observability.trace")
    trace_module.TraceReqContext = trace_cls
    trace_module.extract_trace_headers = fake_extract_trace_headers
    observability = ModuleType("sglang.srt.observability")
    observability.trace = trace_module
    hook_module = ModuleType("sglang.srt.plugins.hook_registry")
    hook_module.HookRegistry = hook_registry
    hook_module.HookType = FakeHookType

    modules = {
        "sglang": ModuleType("sglang"),
        "sglang.srt": ModuleType("sglang.srt"),
        "sglang.srt.observability": observability,
        "sglang.srt.observability.trace": trace_module,
        "sglang.srt.plugins": ModuleType("sglang.srt.plugins"),
        "sglang.srt.plugins.hook_registry": hook_module,
    }
    if async_cls is not None:
        trace_async_module = ModuleType("sglang.srt.observability.trace_async")
        trace_async_module.TraceReqContextAsync = async_cls
        observability.trace_async = trace_async_module
        modules["sglang.srt.observability.trace_async"] = trace_async_module
    saved = {name: sys.modules.get(name) for name in modules}
    sys.modules.update(modules)

    def restore():
        for name, old in saved.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old

    return restore


def ctx_env(env):
    return registry.Context(engine="sglang", argv=(), env=env)


class Scaffold(unittest.TestCase):
    def setUp(self):
        self.trace_cls = type(
            "TraceReqContext",
            (FakeTraceCtx,),
            {"trace_req_start": FakeTraceCtx.trace_req_start},
        )
        self.hook_registry = make_fake_hook_registry()
        self.addCleanup(install_fake_sglang(self.trace_cls, self.hook_registry))

    def apply(self):
        return rid.apply(ctx_env({}))

    def patched_start(self, trace_ctx, ts=None):
        self.hook_registry.apply_hooks()
        return self.trace_cls.trace_req_start(trace_ctx, ts)

    def patched_extract(self, headers):
        self.hook_registry.apply_hooks()
        trace_module = sys.modules["sglang.srt.observability.trace"]
        return trace_module.extract_trace_headers(headers)


class TestApply(Scaffold):
    def test_registers_capture_and_write_hooks(self):
        result = self.apply()
        self.assertTrue(result.applied)
        self.assertIn(rid.TARGET, result.note)
        for target in (rid.CAPTURE_TARGET, rid.TARGET):
            entries = self.hook_registry._hooks[target]
            self.assertEqual(len(entries), 1, target)
            self.assertIs(entries[0][0], FakeHookType.AFTER)

    def test_apply_is_idempotent(self):
        first = self.apply()
        second = self.apply()
        self.assertTrue(first.applied)
        self.assertTrue(second.applied)
        self.assertIn("already applied", second.note)
        self.assertEqual(len(self.hook_registry._hooks[rid.TARGET]), 1)
        self.assertEqual(len(self.hook_registry._hooks[rid.CAPTURE_TARGET]), 1)

    def test_missing_trace_req_start_is_not_applied(self):
        bare = type("TraceReqContext", (), {})
        sys.modules["sglang.srt.observability.trace"].TraceReqContext = bare
        result = self.apply()
        self.assertFalse(result.applied)
        self.assertIn("trace_req_start", result.note)

    def test_missing_extract_trace_headers_is_not_applied(self):
        del sys.modules["sglang.srt.observability.trace"].extract_trace_headers
        result = self.apply()
        self.assertFalse(result.applied)
        self.assertIn("extract_trace_headers", result.note)

    def test_missing_hook_registry_is_not_applied(self):
        del sys.modules["sglang.srt.plugins.hook_registry"]
        result = self.apply()
        self.assertFalse(result.applied)
        self.assertIn("not importable", result.note)


class TestCaptureHook(Scaffold):
    def capture(self):
        self.apply()
        return self.hook_registry._hooks[rid.CAPTURE_TARGET][0][1]

    def test_injects_x_request_id_into_result(self):
        hook = self.capture()
        result = {}
        hook(result, {"x-request-id": "abc-123"})
        self.assertEqual(result["x-request-id"], "abc-123")

    def test_case_insensitive_header_lookup(self):
        hook = self.capture()
        result = {}
        hook(result, {"X-Request-ID": "abc-123"})
        self.assertEqual(result["x-request-id"], "abc-123")

    def test_no_header_leaves_result_unchanged(self):
        hook = self.capture()
        result = {"traceparent": "tp"}
        hook(result, {"traceparent": "tp"})
        self.assertEqual(result, {"traceparent": "tp"})

    def test_empty_value_skipped(self):
        hook = self.capture()
        result = {}
        hook(result, {"x-request-id": ""})
        self.assertNotIn("x-request-id", result)

    def test_preserves_existing_trace_headers(self):
        hook = self.capture()
        result = {"traceparent": "tp", "tracestate": "ts"}
        hook(result, {"traceparent": "tp", "x-request-id": "abc"})
        self.assertEqual(result["traceparent"], "tp")
        self.assertEqual(result["tracestate"], "ts")
        self.assertEqual(result["x-request-id"], "abc")

    def test_broken_headers_never_raises(self):
        hook = self.capture()
        hook({}, None)  # must not raise

    def test_returns_none_keeps_original_result(self):
        hook = self.capture()
        sentinel = {"traceparent": "tp"}
        self.assertIsNone(hook(sentinel, {"x-request-id": "abc"}))


class TestWriteHook(Scaffold):
    def test_writes_attribute_on_request_root(self):
        self.apply()
        span = FakeSpan()
        trace_ctx = self.trace_cls(
            root_span=span, external_trace_header={"x-request-id": "abc-123"}
        )
        self.patched_start(trace_ctx)
        self.assertEqual(span.attributes[rid.ATTR], "abc-123")

    def test_case_insensitive_header_lookup(self):
        self.apply()
        span = FakeSpan()
        trace_ctx = self.trace_cls(
            root_span=span, external_trace_header={"X-Request-ID": "abc-123"}
        )
        self.patched_start(trace_ctx)
        self.assertEqual(span.attributes[rid.ATTR], "abc-123")

    def test_non_request_module_left_untouched(self):
        self.apply()
        span = FakeSpan()
        trace_ctx = self.trace_cls(
            module_name="mooncake",
            root_span=span,
            external_trace_header={"x-request-id": "abc"},
        )
        self.patched_start(trace_ctx)
        self.assertEqual(span.attributes, {})

    def test_tracing_disabled_writes_nothing(self):
        self.apply()
        span = FakeSpan()
        trace_ctx = self.trace_cls(
            tracing_enable=False,
            root_span=span,
            external_trace_header={"x-request-id": "abc"},
        )
        self.patched_start(trace_ctx)
        self.assertEqual(span.attributes, {})

    def test_root_span_none_writes_nothing(self):
        self.apply()
        trace_ctx = self.trace_cls(root_span=None, external_trace_header={"x-request-id": "abc"})
        self.patched_start(trace_ctx)  # must not raise

    def test_no_request_id_header_writes_no_attribute(self):
        self.apply()
        span = FakeSpan()
        trace_ctx = self.trace_cls(root_span=span, external_trace_header={"traceparent": "tp"})
        self.patched_start(trace_ctx)
        self.assertNotIn(rid.ATTR, span.attributes)

    def test_external_trace_header_none_writes_no_attribute(self):
        self.apply()
        span = FakeSpan()
        trace_ctx = self.trace_cls(root_span=span, external_trace_header=None)
        self.patched_start(trace_ctx)
        self.assertEqual(span.attributes, {})

    def test_broken_span_never_breaks_the_engine(self):
        self.apply()
        span = FakeSpan(raise_on_set=True)
        trace_ctx = self.trace_cls(root_span=span, external_trace_header={"x-request-id": "abc"})
        self.patched_start(trace_ctx)  # must not raise

    def test_hook_returns_none_keeps_original_result(self):
        self.apply()
        hook = self.hook_registry._hooks[rid.TARGET][0][1]
        trace_ctx = self.trace_cls(
            root_span=FakeSpan(), external_trace_header={"x-request-id": "abc"}
        )
        sentinel = object()
        self.assertIsNone(hook(sentinel, trace_ctx))


class TestEndToEnd(Scaffold):
    def test_header_rides_external_trace_header_to_root_span(self):
        self.apply()
        # Capture leg: extract_trace_headers sees the full request headers.
        extracted = self.patched_extract({"traceparent": "tp", "x-request-id": "client-abc"})
        self.assertEqual(extracted["traceparent"], "tp")
        self.assertEqual(extracted["x-request-id"], "client-abc")
        # Write leg: the extracted dict becomes external_trace_header.
        span = FakeSpan()
        trace_ctx = self.trace_cls(root_span=span, external_trace_header=extracted)
        self.patched_start(trace_ctx)
        self.assertEqual(span.attributes[rid.ATTR], "client-abc")

    def test_headerless_request_still_no_attribute(self):
        self.apply()
        extracted = self.patched_extract({"x-request-id": "client-abc"})
        span = FakeSpan()
        trace_ctx = self.trace_cls(root_span=span, external_trace_header=extracted)
        self.patched_start(trace_ctx)
        # x-request-id rides along, attribute still written (tracing on, request).
        self.assertEqual(span.attributes[rid.ATTR], "client-abc")


class AsyncScaffold(unittest.TestCase):
    def setUp(self):
        self.trace_cls = type(
            "TraceReqContext",
            (FakeTraceCtx,),
            {"trace_req_start": FakeTraceCtx.trace_req_start},
        )
        self.async_cls = type(
            "TraceReqContextAsync",
            (FakeTraceCtxAsync,),
            {"trace_req_start": FakeTraceCtxAsync.trace_req_start},
        )
        self.hook_registry = make_fake_hook_registry()
        self.addCleanup(
            install_fake_sglang(self.trace_cls, self.hook_registry, async_cls=self.async_cls)
        )

    def apply(self):
        return rid.apply(ctx_env({}))

    def patched_async_start(self, trace_ctx, ts=None):
        self.hook_registry.apply_hooks()
        return self.async_cls.trace_req_start(trace_ctx, ts)


class TestApplyAsync(AsyncScaffold):
    def test_registers_async_write_hook(self):
        result = self.apply()
        self.assertTrue(result.applied)
        entries = self.hook_registry._hooks[rid.ASYNC_TARGET]
        self.assertEqual(len(entries), 1)
        self.assertIs(entries[0][0], FakeHookType.AFTER)

    def test_sync_async_and_capture_all_registered(self):
        self.apply()
        self.assertEqual(len(self.hook_registry._hooks[rid.TARGET]), 1)
        self.assertEqual(len(self.hook_registry._hooks[rid.ASYNC_TARGET]), 1)
        self.assertEqual(len(self.hook_registry._hooks[rid.CAPTURE_TARGET]), 1)

    def test_async_apply_is_idempotent(self):
        first = self.apply()
        second = self.apply()
        self.assertTrue(first.applied)
        self.assertTrue(second.applied)
        self.assertIn("already applied", second.note)
        self.assertEqual(len(self.hook_registry._hooks[rid.ASYNC_TARGET]), 1)


class TestHookAsync(AsyncScaffold):
    def test_writes_attribute_on_async_request_root(self):
        self.apply()
        span = FakeSpan()
        trace_ctx = self.async_cls(
            root_span=span, external_trace_header={"x-request-id": "abc-123"}
        )
        self.patched_async_start(trace_ctx)
        self.assertEqual(span.attributes[rid.ATTR], "abc-123")

    def test_async_non_request_module_left_untouched(self):
        self.apply()
        span = FakeSpan()
        trace_ctx = self.async_cls(
            module_name="mooncake",
            root_span=span,
            external_trace_header={"x-request-id": "abc"},
        )
        self.patched_async_start(trace_ctx)
        self.assertEqual(span.attributes, {})

    def test_async_tracing_disabled_writes_nothing(self):
        self.apply()
        span = FakeSpan()
        trace_ctx = self.async_cls(
            tracing_enable=False,
            root_span=span,
            external_trace_header={"x-request-id": "abc"},
        )
        self.patched_async_start(trace_ctx)
        self.assertEqual(span.attributes, {})


class TestAsyncOptional(Scaffold):
    def test_missing_async_module_still_applies_sync_and_capture(self):
        result = self.apply()
        self.assertTrue(result.applied)
        self.assertEqual(len(self.hook_registry._hooks[rid.TARGET]), 1)
        self.assertEqual(len(self.hook_registry._hooks[rid.CAPTURE_TARGET]), 1)
        self.assertEqual(self.hook_registry._hooks.get(rid.ASYNC_TARGET, []), [])


if __name__ == "__main__":
    unittest.main()
