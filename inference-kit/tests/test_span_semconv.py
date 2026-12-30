import sys
import types
import unittest
from collections import defaultdict
from enum import Enum
from types import ModuleType, SimpleNamespace
from unittest import mock

from inference_kit import registry
from inference_kit.features._observability import span_semconv as ss


class FakeSpan:
    def __init__(self, raise_on_update=False):
        self.name = "Prefill Req abcd1234"
        self.attributes = {}
        self.raise_on_update = raise_on_update

    def update_name(self, name):
        if self.raise_on_update:
            raise RuntimeError("span exporter exploded")
        self.name = name

    def set_attribute(self, key, value):
        self.attributes[key] = value


class FakeTraceCtx:
    """Stands in for TraceReqContext: same fields the hook reads."""

    def __init__(
        self,
        tracing_enable=True,
        module_name="request",
        root_span=None,
        role="prefill",
        rid="abcd1234",
    ):
        self.tracing_enable = tracing_enable
        self.module_name = module_name
        self.root_span = root_span
        self.role = role
        self.rid = rid

    def trace_req_start(self, ts=None):
        # Original body creates the root span; the fake presets it.
        return None


class FakeTraceCtxAsync:
    """Stands in for TraceReqContextAsync (v0.5.21 async mode): module_name lives
    in ``_init_args`` and there is NO direct ``module_name`` attribute. The root
    span is created in THIS (main/tokenizer) process, not the exporter."""

    def __init__(
        self,
        tracing_enable=True,
        module_name="request",
        root_span=None,
        role="prefill",
        rid="abcd1234",
    ):
        self.tracing_enable = tracing_enable
        self.root_span = root_span
        self.rid = rid
        self._init_args = {"role": role, "module_name": module_name, "rid": rid}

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


def install_fake_sglang(trace_cls, hook_registry, served_model_name="qwen3.5-4b", async_cls=None):
    """Inject the sglang module tree apply() imports; returns cleanup. When
    ``async_cls`` is given, also install the trace_async module so apply() can
    register the async root-span hook; otherwise that import fails (best-effort)."""
    trace_module = ModuleType("sglang.srt.observability.trace")
    trace_module.TraceReqContext = trace_cls
    hook_module = ModuleType("sglang.srt.plugins.hook_registry")
    hook_module.HookRegistry = hook_registry
    hook_module.HookType = FakeHookType
    runtime_context = ModuleType("sglang.srt.runtime_context")
    runtime_context.get_serving = lambda: SimpleNamespace(served_model_name=served_model_name)

    modules = {
        "sglang": ModuleType("sglang"),
        "sglang.srt": ModuleType("sglang.srt"),
        "sglang.srt.observability": ModuleType("sglang.srt.observability"),
        "sglang.srt.observability.trace": trace_module,
        "sglang.srt.plugins": ModuleType("sglang.srt.plugins"),
        "sglang.srt.plugins.hook_registry": hook_module,
        "sglang.srt.runtime_context": runtime_context,
    }
    if async_cls is not None:
        trace_async_module = ModuleType("sglang.srt.observability.trace_async")
        trace_async_module.TraceReqContextAsync = async_cls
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
        ss._MODEL_CACHE = ""
        self.addCleanup(lambda: setattr(ss, "_MODEL_CACHE", ""))
        self.trace_cls = type(
            "TraceReqContext",
            (FakeTraceCtx,),
            {"trace_req_start": FakeTraceCtx.trace_req_start},
        )
        self.hook_registry = make_fake_hook_registry()
        self.addCleanup(install_fake_sglang(self.trace_cls, self.hook_registry))

    def apply(self):
        return ss.apply(ctx_env({}))

    def patched_start(self, trace_ctx, ts=None):
        self.hook_registry.apply_hooks()
        return self.trace_cls.trace_req_start(trace_ctx, ts)


class TestApply(Scaffold):
    def test_registers_after_hook_on_target(self):
        result = self.apply()
        self.assertTrue(result.applied)
        self.assertIn(ss.TARGET, result.note)
        entries = self.hook_registry._hooks[ss.TARGET]
        self.assertEqual(len(entries), 1)
        self.assertIs(entries[0][0], FakeHookType.AFTER)

    def test_apply_is_idempotent(self):
        first = self.apply()
        second = self.apply()
        self.assertTrue(first.applied)
        self.assertTrue(second.applied)
        self.assertIn("already applied", second.note)
        self.assertEqual(len(self.hook_registry._hooks[ss.TARGET]), 1)

    def test_missing_target_method_is_not_applied(self):
        bare = type("TraceReqContext", (), {})
        sys.modules["sglang.srt.observability.trace"].TraceReqContext = bare
        result = self.apply()
        self.assertFalse(result.applied)
        self.assertIn("trace_req_start", result.note)

    def test_missing_hook_registry_is_not_applied(self):
        del sys.modules["sglang.srt.plugins.hook_registry"]
        result = self.apply()
        self.assertFalse(result.applied)
        self.assertIn("not importable", result.note)


class TestHook(Scaffold):
    def test_renames_request_root_span_to_chat_model(self):
        self.apply()
        span = FakeSpan()
        trace_ctx = self.trace_cls(root_span=span)
        self.patched_start(trace_ctx)

        self.assertEqual(span.name, "chat qwen3.5-4b")
        self.assertEqual(span.attributes["gen_ai.operation.name"], "chat")
        self.assertEqual(span.attributes["gen_ai.provider.name"], "sglang")
        self.assertEqual(span.attributes["gen_ai.request.model"], "qwen3.5-4b")

    def test_non_request_module_left_untouched(self):
        self.apply()
        span = FakeSpan()
        trace_ctx = self.trace_cls(module_name="mooncake", root_span=span)
        self.patched_start(trace_ctx)
        self.assertEqual(span.name, "Prefill Req abcd1234")
        self.assertEqual(span.attributes, {})

    def test_tracing_disabled_renames_nothing(self):
        self.apply()
        span = FakeSpan()
        trace_ctx = self.trace_cls(tracing_enable=False, root_span=span)
        self.patched_start(trace_ctx)
        self.assertEqual(span.name, "Prefill Req abcd1234")

    def test_root_span_none_renames_nothing(self):
        self.apply()
        trace_ctx = self.trace_cls(root_span=None)
        self.patched_start(trace_ctx)  # must not raise

    def test_broken_span_never_breaks_the_engine(self):
        self.apply()
        span = FakeSpan(raise_on_update=True)
        trace_ctx = self.trace_cls(root_span=span)
        self.patched_start(trace_ctx)  # must not raise

    def test_hook_returns_none_keeps_original_result(self):
        self.apply()
        hook = self.hook_registry._hooks[ss.TARGET][0][1]
        trace_ctx = self.trace_cls(root_span=FakeSpan())
        sentinel = object()
        self.assertIsNone(hook(sentinel, trace_ctx))

    def test_unresolved_model_falls_back_to_chat_only(self):
        ss._MODEL_CACHE = ""
        sys.modules["sglang.srt.runtime_context"].get_serving = lambda: SimpleNamespace(
            served_model_name=""
        )
        self.apply()
        span = FakeSpan()
        trace_ctx = self.trace_cls(root_span=span)
        self.patched_start(trace_ctx)
        self.assertEqual(span.name, "chat")
        self.assertEqual(span.attributes["gen_ai.operation.name"], "chat")
        self.assertEqual(span.attributes["gen_ai.provider.name"], "sglang")
        self.assertNotIn("gen_ai.request.model", span.attributes)


class TestModelResolution(unittest.TestCase):
    def setUp(self):
        ss._MODEL_CACHE = ""
        self.addCleanup(lambda: setattr(ss, "_MODEL_CACHE", ""))

    def test_serving_served_model_name(self):
        rc = ModuleType("sglang.srt.runtime_context")
        rc.get_serving = lambda: SimpleNamespace(served_model_name="my-model")
        saved = sys.modules.get("sglang.srt.runtime_context")
        sys.modules["sglang.srt.runtime_context"] = rc
        self.addCleanup(
            lambda: (
                sys.modules.__setitem__("sglang.srt.runtime_context", saved)
                if saved is not None
                else sys.modules.pop("sglang.srt.runtime_context", None)
            )
        )
        self.assertEqual(ss._default_resolve_model(), "my-model")

    def test_caches_after_success(self):
        rc = ModuleType("sglang.srt.runtime_context")
        calls = {"n": 0}

        def serving():
            calls["n"] += 1
            return SimpleNamespace(served_model_name="cached-model")

        rc.get_serving = serving
        saved = sys.modules.get("sglang.srt.runtime_context")
        sys.modules["sglang.srt.runtime_context"] = rc
        self.addCleanup(
            lambda: (
                sys.modules.__setitem__("sglang.srt.runtime_context", saved)
                if saved is not None
                else sys.modules.pop("sglang.srt.runtime_context", None)
            )
        )
        self.assertEqual(ss._default_resolve_model(), "cached-model")
        self.assertEqual(ss._default_resolve_model(), "cached-model")
        self.assertEqual(calls["n"], 1)


class AsyncScaffold(unittest.TestCase):
    """Both sync and async classes installed (async mode, SGLANG_TRACE_ASYNC=1)."""

    def setUp(self):
        ss._MODEL_CACHE = ""
        self.addCleanup(lambda: setattr(ss, "_MODEL_CACHE", ""))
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
        return ss.apply(ctx_env({}))

    def patched_async_start(self, trace_ctx, ts=None):
        self.hook_registry.apply_hooks()
        return self.async_cls.trace_req_start(trace_ctx, ts)


class TestApplyAsync(AsyncScaffold):
    def test_registers_after_hook_on_async_target(self):
        result = self.apply()
        self.assertTrue(result.applied)
        entries = self.hook_registry._hooks[ss.ASYNC_TARGET]
        self.assertEqual(len(entries), 1)
        self.assertIs(entries[0][0], FakeHookType.AFTER)

    def test_sync_and_async_both_registered(self):
        self.apply()
        self.assertEqual(len(self.hook_registry._hooks[ss.TARGET]), 1)
        self.assertEqual(len(self.hook_registry._hooks[ss.ASYNC_TARGET]), 1)

    def test_async_apply_is_idempotent(self):
        first = self.apply()
        second = self.apply()
        self.assertTrue(first.applied)
        self.assertTrue(second.applied)
        self.assertIn("already applied", second.note)
        self.assertEqual(len(self.hook_registry._hooks[ss.ASYNC_TARGET]), 1)


class TestHookAsync(AsyncScaffold):
    def test_renames_async_request_root_span_to_chat_model(self):
        self.apply()
        span = FakeSpan()
        trace_ctx = self.async_cls(root_span=span)  # module_name in _init_args
        self.patched_async_start(trace_ctx)
        self.assertEqual(span.name, "chat qwen3.5-4b")
        self.assertEqual(span.attributes["gen_ai.operation.name"], "chat")
        self.assertEqual(span.attributes["gen_ai.provider.name"], "sglang")
        self.assertEqual(span.attributes["gen_ai.request.model"], "qwen3.5-4b")

    def test_async_non_request_module_left_untouched(self):
        self.apply()
        span = FakeSpan()
        trace_ctx = self.async_cls(module_name="mooncake", root_span=span)
        self.patched_async_start(trace_ctx)
        self.assertEqual(span.name, "Prefill Req abcd1234")
        self.assertEqual(span.attributes, {})

    def test_async_tracing_disabled_renames_nothing(self):
        self.apply()
        span = FakeSpan()
        trace_ctx = self.async_cls(tracing_enable=False, root_span=span)
        self.patched_async_start(trace_ctx)
        self.assertEqual(span.name, "Prefill Req abcd1234")

    def test_async_root_span_none_renames_nothing(self):
        self.apply()
        trace_ctx = self.async_cls(root_span=None)
        self.patched_async_start(trace_ctx)  # must not raise

    def test_async_broken_span_never_breaks_the_engine(self):
        self.apply()
        span = FakeSpan(raise_on_update=True)
        trace_ctx = self.async_cls(root_span=span)
        self.patched_async_start(trace_ctx)  # must not raise


class TestAsyncOptional(Scaffold):
    """Sync-only install (no trace_async module): async hook is best-effort."""

    def test_missing_async_module_still_applies_sync(self):
        result = self.apply()
        self.assertTrue(result.applied)
        self.assertEqual(len(self.hook_registry._hooks[ss.TARGET]), 1)
        self.assertEqual(self.hook_registry._hooks.get(ss.ASYNC_TARGET, []), [])


def make_fake_otel():
    """A stand-in for opentelemetry.sdk.trace mirroring the real SDK contract:
    TracerProvider accepts add_span_processor(p) after construction and records
    its processor list. The SpanProcessor base class provides
    on_start(span, parent_context)/on_end/shutdown/force_flush."""
    sdk = types.ModuleType("opentelemetry.sdk.trace")

    class SpanProcessor:
        def on_start(self, span, parent_context=None):
            pass

        def on_end(self, span):
            pass

        def shutdown(self):
            pass

        def force_flush(self, timeout_millis=None):
            return True

    class TracerProvider:
        def __init__(
            self,
            sampler=None,
            resource=None,
            shutdown_on_exit=True,
            id_generator=None,
            span_processors=None,
        ):
            self._processors = list(span_processors or [])

        def add_span_processor(self, processor):
            self._processors.append(processor)

    sdk.SpanProcessor = SpanProcessor
    sdk.TracerProvider = TracerProvider
    return sdk


def install_fake_otel(test):
    sdk = make_fake_otel()
    modules = {
        "opentelemetry": types.ModuleType("opentelemetry"),
        "opentelemetry.sdk": types.ModuleType("opentelemetry.sdk"),
        "opentelemetry.sdk.trace": sdk,
    }
    patcher = mock.patch.dict(sys.modules, modules)
    patcher.start()
    test.addCleanup(patcher.stop)
    return sdk


class FakeStripSpan:
    def __init__(self, name, raise_on_update=False):
        self.name = name
        self.raise_on_update = raise_on_update

    def update_name(self, name):
        if self.raise_on_update:
            raise RuntimeError("span exporter exploded")
        self.name = name


class HostPidScaffold(unittest.TestCase):
    def setUp(self):
        ss._MODEL_CACHE = ""
        self.addCleanup(lambda: setattr(ss, "_MODEL_CACHE", ""))
        self.trace_cls = type(
            "TraceReqContext",
            (FakeTraceCtx,),
            {"trace_req_start": FakeTraceCtx.trace_req_start},
        )
        self.hook_registry = make_fake_hook_registry()
        self.addCleanup(install_fake_sglang(self.trace_cls, self.hook_registry))
        self.sdk = install_fake_otel(self)

    def apply(self):
        return ss.apply(ctx_env({}))

    def processor(self):
        result = self.apply()
        assert result.applied, result.note
        provider = self.sdk.TracerProvider()
        self.assertEqual(len(provider._processors), 1)
        return provider._processors[0]


class TestHostPidApply(HostPidScaffold):
    def test_registers_one_strip_processor_per_provider(self):
        proc = self.processor()
        self.assertIsInstance(proc, self.sdk.SpanProcessor)

    def test_apply_is_idempotent_no_double_processor(self):
        first = self.apply()
        second = self.apply()
        self.assertTrue(first.applied)
        self.assertTrue(second.applied)
        provider = self.sdk.TracerProvider()
        self.assertEqual(len(provider._processors), 1)

    def test_root_hook_still_registered_alongside_processor(self):
        self.apply()
        self.assertEqual(len(self.hook_registry._hooks[ss.TARGET]), 1)
        provider = self.sdk.TracerProvider()
        self.assertEqual(len(provider._processors), 1)

    def test_missing_otel_still_applies_root_hook(self):
        # No fake otel installed and real SDK absent in this venv: the processor
        # leg is best-effort skipped, the root-rename hook must still apply.
        with mock.patch.dict(sys.modules, {"opentelemetry.sdk.trace": None}):
            result = ss.apply(ctx_env({}))
        self.assertTrue(result.applied)
        self.assertEqual(len(self.hook_registry._hooks[ss.TARGET]), 1)


class TestHostPidProcessor(HostPidScaffold):
    def test_strips_suffix_keeps_rank(self):
        proc = self.processor()
        span = FakeStripSpan("Tokenizer [TP 0] (host:abcd1234 | pid:123)")
        proc.on_start(span)
        self.assertEqual(span.name, "Tokenizer [TP 0]")

    def test_strips_suffix_multiple_ranks(self):
        proc = self.processor()
        span = FakeStripSpan("Scheduler [TP 0] [DP 1] (host:deadbeef | pid:7)")
        proc.on_start(span)
        self.assertEqual(span.name, "Scheduler [TP 0] [DP 1]")

    def test_strips_suffix_no_rank(self):
        proc = self.processor()
        span = FakeStripSpan("Tokenizer(host:abcd1234 | pid:42)")
        proc.on_start(span)
        self.assertEqual(span.name, "Tokenizer")

    def test_non_matching_name_untouched(self):
        proc = self.processor()
        for name in ("chat qwen3.5-4b", "POST /v1/chat/completions", "mooncake send"):
            span = FakeStripSpan(name)
            proc.on_start(span)
            self.assertEqual(span.name, name)

    def test_broken_span_never_breaks_the_engine(self):
        proc = self.processor()
        span = FakeStripSpan("Tokenizer [TP 0] (host:abcd1234 | pid:1)", raise_on_update=True)
        proc.on_start(span)  # must not raise

    def test_on_start_accepts_parent_context(self):
        proc = self.processor()
        span = FakeStripSpan("Tokenizer [TP 0] (host:abcd1234 | pid:1)")
        proc.on_start(span, object())  # real SDK passes parent_context
        self.assertEqual(span.name, "Tokenizer [TP 0]")


try:
    import opentelemetry.sdk.trace as _real_sdk  # noqa: F401

    HAVE_OTEL = True
except ImportError:
    HAVE_OTEL = False


@unittest.skipUnless(HAVE_OTEL, "opentelemetry-sdk not installed")
class TestHostPidRealSDK(unittest.TestCase):
    def setUp(self):
        import opentelemetry.sdk.trace as sdk

        self.sdk = sdk
        self.original_init = sdk.TracerProvider.__init__
        self.addCleanup(self._restore)
        ss._MODEL_CACHE = ""
        self.addCleanup(lambda: setattr(ss, "_MODEL_CACHE", ""))
        self.trace_cls = type(
            "TraceReqContext",
            (FakeTraceCtx,),
            {"trace_req_start": FakeTraceCtx.trace_req_start},
        )
        self.hook_registry = make_fake_hook_registry()
        self.addCleanup(install_fake_sglang(self.trace_cls, self.hook_registry))
        result = ss.apply(ctx_env({}))
        assert result.applied, result.note

    def _restore(self):
        self.sdk.TracerProvider.__init__ = self.original_init

    def test_thread_span_name_stripped_on_start(self):
        provider = self.sdk.TracerProvider()
        tracer = provider.get_tracer("r13-test")
        span = tracer.start_span("Tokenizer [TP 0] (host:abcd1234 | pid:123)")
        self.assertEqual(span.name, "Tokenizer [TP 0]")
        span.end()

    def test_non_thread_span_name_untouched(self):
        provider = self.sdk.TracerProvider()
        tracer = provider.get_tracer("r13-test")
        span = tracer.start_span("chat qwen3.5-4b")
        self.assertEqual(span.name, "chat qwen3.5-4b")
        span.end()


if __name__ == "__main__":
    unittest.main()
