import json
import sys
import unittest
from collections import defaultdict
from enum import Enum
from types import ModuleType, SimpleNamespace

from inference_kit import registry
from inference_kit.features._observability import request_end_log as rel

TRACE_ID = "a" * 32
SPAN_ID = "b" * 16


class FakeTraceCtx:
    """Stands in for TraceReqContext at request finish: the root span has been
    ended (root_span=None) but root_span_context survives, carrying trace_id."""

    def __init__(
        self,
        tracing_enable=True,
        module_name="request",
        rid="abcd1234",
        root_span_context="ctx",
        role="prefill",
    ):
        self.tracing_enable = tracing_enable
        self.module_name = module_name
        self.rid = rid
        self.root_span_context = root_span_context
        self.root_span = None  # already ended by trace_req_finish
        self.role = role

    def trace_req_finish(self, ts=None, attrs=None):
        return None


class FakeTraceCtxAsync:
    """Async variant (v0.5.21): module_name lives in _init_args, no direct attr.
    trace_req_finish runs in the main process; the exporter only calls abort()."""

    def __init__(
        self,
        tracing_enable=True,
        module_name="request",
        rid="abcd1234",
        root_span_context="ctx",
        role="prefill",
    ):
        self.tracing_enable = tracing_enable
        self.rid = rid
        self.root_span_context = root_span_context
        self.root_span = None
        self._init_args = {"role": role, "module_name": module_name, "rid": rid}

    def trace_req_finish(self, ts=None, attrs=None):
        return None


class FakeHookType(Enum):
    AFTER = "after"


def make_fake_hook_registry():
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


def install_fake_sglang(trace_cls, hook_registry, async_cls=None):
    trace_module = ModuleType("sglang.srt.observability.trace")
    trace_module.TraceReqContext = trace_cls
    hook_module = ModuleType("sglang.srt.plugins.hook_registry")
    hook_module.HookRegistry = hook_registry
    hook_module.HookType = FakeHookType
    modules = {
        "sglang": ModuleType("sglang"),
        "sglang.srt": ModuleType("sglang.srt"),
        "sglang.srt.observability": ModuleType("sglang.srt.observability"),
        "sglang.srt.observability.trace": trace_module,
        "sglang.srt.plugins": ModuleType("sglang.srt.plugins"),
        "sglang.srt.plugins.hook_registry": hook_module,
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


SAMPLE_ATTRS = {
    "gen_ai.usage.prompt_tokens": 12,
    "gen_ai.usage.completion_tokens": 5,
    "gen_ai.usage.cached_tokens": 3,
    "gen_ai.latency.e2e": 0.42,
    "gen_ai.latency.time_to_first_token": 0.1,
    "gen_ai.latency.time_in_model_decode": 0.32,
    "gen_ai.latency.time_in_model_prefill": 0.08,
    "gen_ai.request.id": "abcd1234",
    "gen_ai.response.finish_reasons": '["stop"]',
    "gen_ai.response.model": "qwen3.5-4b",
}


class Scaffold(unittest.TestCase):
    def setUp(self):
        self.records = []
        self.trace_cls = type(
            "TraceReqContext",
            (FakeTraceCtx,),
            {"trace_req_finish": FakeTraceCtx.trace_req_finish},
        )
        self.hook_registry = make_fake_hook_registry()
        self.addCleanup(install_fake_sglang(self.trace_cls, self.hook_registry))
        # Inject deterministic trace-id resolution + a capturing emitter so the
        # hook never imports opentelemetry / writes stdout under test.
        self._orig_ids = rel._default_trace_ids
        self._orig_emit = rel._default_emit
        rel._default_trace_ids = lambda ctx: (TRACE_ID, SPAN_ID)
        rel._default_emit = self.records.append
        self.addCleanup(self._restore)

    def _restore(self):
        rel._default_trace_ids = self._orig_ids
        rel._default_emit = self._orig_emit

    def apply(self):
        return rel.apply(ctx_env({}))

    def patched_finish(self, trace_ctx, ts=None, attrs=None):
        self.hook_registry.apply_hooks()
        return self.trace_cls.trace_req_finish(trace_ctx, ts, attrs=attrs)


class TestApply(Scaffold):
    def test_registers_after_hook_on_target(self):
        result = self.apply()
        self.assertTrue(result.applied)
        self.assertIn(rel.TARGET, result.note)
        entries = self.hook_registry._hooks[rel.TARGET]
        self.assertEqual(len(entries), 1)
        self.assertIs(entries[0][0], FakeHookType.AFTER)

    def test_apply_is_idempotent(self):
        first = self.apply()
        second = self.apply()
        self.assertTrue(first.applied)
        self.assertTrue(second.applied)
        self.assertIn("already applied", second.note)
        self.assertEqual(len(self.hook_registry._hooks[rel.TARGET]), 1)

    def test_missing_target_method_is_not_applied(self):
        bare = type("TraceReqContext", (), {})
        sys.modules["sglang.srt.observability.trace"].TraceReqContext = bare
        result = self.apply()
        self.assertFalse(result.applied)
        self.assertIn("trace_req_finish", result.note)

    def test_missing_hook_registry_is_not_applied(self):
        del sys.modules["sglang.srt.plugins.hook_registry"]
        result = self.apply()
        self.assertFalse(result.applied)
        self.assertIn("not importable", result.note)


class TestHook(Scaffold):
    def test_emits_k11_record_with_tokens_and_latency(self):
        self.apply()
        trace_ctx = self.trace_cls(rid="abcd1234")
        self.patched_finish(trace_ctx, ts=1, attrs=dict(SAMPLE_ATTRS))
        self.assertEqual(len(self.records), 1)
        rec = self.records[0]
        self.assertEqual(rec["msg"], "request_end")
        self.assertEqual(rec["level"], "INFO")
        self.assertEqual(rec["component"], "sglang")
        self.assertEqual(rec["x_request_id"], "abcd1234")
        self.assertEqual(rec["trace_id"], TRACE_ID)
        self.assertEqual(rec["span_id"], SPAN_ID)
        self.assertIn("ts", rec)
        self.assertEqual(rec["prompt_tokens"], 12)
        self.assertEqual(rec["completion_tokens"], 5)
        self.assertEqual(rec["cached_tokens"], 3)
        self.assertEqual(rec["e2e_latency_s"], 0.42)
        self.assertEqual(rec["ttft_s"], 0.1)
        self.assertEqual(rec["finish_reason"], "stop")
        self.assertEqual(rec["model"], "qwen3.5-4b")

    def test_record_is_json_serializable(self):
        self.apply()
        self.patched_finish(self.trace_cls(), attrs=dict(SAMPLE_ATTRS))
        json.dumps(self.records[0])  # must not raise

    def test_missing_attrs_still_emits_core_fields(self):
        self.apply()
        self.patched_finish(self.trace_cls(rid="r1"), attrs=None)
        self.assertEqual(len(self.records), 1)
        rec = self.records[0]
        self.assertEqual(rec["trace_id"], TRACE_ID)
        self.assertEqual(rec["x_request_id"], "r1")
        self.assertNotIn("completion_tokens", rec)

    def test_non_request_module_emits_nothing(self):
        self.apply()
        self.patched_finish(self.trace_cls(module_name="mooncake"), attrs=SAMPLE_ATTRS)
        self.assertEqual(self.records, [])

    def test_tracing_disabled_emits_nothing(self):
        self.apply()
        self.patched_finish(self.trace_cls(tracing_enable=False), attrs=SAMPLE_ATTRS)
        self.assertEqual(self.records, [])

    def test_invalid_trace_id_emits_nothing(self):
        rel._default_trace_ids = lambda ctx: ("", "")
        self.apply()
        self.patched_finish(self.trace_cls(), attrs=SAMPLE_ATTRS)
        self.assertEqual(self.records, [])

    def test_broken_emitter_never_breaks_the_engine(self):
        def boom(rec):
            raise RuntimeError("stdout exploded")

        rel._default_emit = boom
        self.apply()
        self.patched_finish(self.trace_cls(), attrs=SAMPLE_ATTRS)  # must not raise

    def test_hook_returns_none_keeps_original_result(self):
        self.apply()
        hook = self.hook_registry._hooks[rel.TARGET][0][1]
        sentinel = object()
        self.assertIsNone(hook(sentinel, self.trace_cls(), attrs=SAMPLE_ATTRS))


class TestTraceIds(unittest.TestCase):
    """Exercise the real _default_trace_ids against a fake opentelemetry."""

    def setUp(self):
        self._orig_ids = rel._default_trace_ids
        self.addCleanup(lambda: setattr(rel, "_default_trace_ids", self._orig_ids))

    def install_otel(self, trace_id, span_id):
        otel = ModuleType("opentelemetry")
        trace_mod = ModuleType("opentelemetry.trace")
        sc = SimpleNamespace(trace_id=trace_id, span_id=span_id)
        span = SimpleNamespace(get_span_context=lambda: sc)
        trace_mod.get_current_span = lambda ctx: span
        otel.trace = trace_mod
        saved = {n: sys.modules.get(n) for n in ("opentelemetry", "opentelemetry.trace")}
        sys.modules["opentelemetry"] = otel
        sys.modules["opentelemetry.trace"] = trace_mod

        def restore():
            for n, old in saved.items():
                if old is None:
                    sys.modules.pop(n, None)
                else:
                    sys.modules[n] = old

        self.addCleanup(restore)

    def test_reads_root_span_context(self):
        self.install_otel(int(TRACE_ID, 16), int(SPAN_ID, 16))
        ctx = SimpleNamespace(root_span_context="ctx")
        self.assertEqual(rel._default_trace_ids(ctx), (TRACE_ID, SPAN_ID))

    def test_zero_trace_id_falls_back_to_carrier(self):
        self.install_otel(0, 0)
        ctx = SimpleNamespace(
            root_span_context="ctx",
            _root_span_carrier={"traceparent": f"00-{TRACE_ID}-{SPAN_ID}-01"},
        )
        self.assertEqual(rel._default_trace_ids(ctx), (TRACE_ID, SPAN_ID))

    def test_carrier_fallback_without_context(self):
        ctx = SimpleNamespace(
            root_span_context=None,
            _root_span_carrier={"traceparent": f"00-{TRACE_ID}-{SPAN_ID}-01"},
        )
        self.assertEqual(rel._default_trace_ids(ctx), (TRACE_ID, SPAN_ID))

    def test_no_context_no_carrier_returns_empty(self):
        ctx = SimpleNamespace(root_span_context=None)
        self.assertEqual(rel._default_trace_ids(ctx), ("", ""))


class AsyncScaffold(unittest.TestCase):
    def setUp(self):
        self.records = []
        self.trace_cls = type(
            "TraceReqContext",
            (FakeTraceCtx,),
            {"trace_req_finish": FakeTraceCtx.trace_req_finish},
        )
        self.async_cls = type(
            "TraceReqContextAsync",
            (FakeTraceCtxAsync,),
            {"trace_req_finish": FakeTraceCtxAsync.trace_req_finish},
        )
        self.hook_registry = make_fake_hook_registry()
        self.addCleanup(
            install_fake_sglang(self.trace_cls, self.hook_registry, async_cls=self.async_cls)
        )
        self._orig_ids = rel._default_trace_ids
        self._orig_emit = rel._default_emit
        rel._default_trace_ids = lambda ctx: (TRACE_ID, SPAN_ID)
        rel._default_emit = self.records.append
        self.addCleanup(self._restore)

    def _restore(self):
        rel._default_trace_ids = self._orig_ids
        rel._default_emit = self._orig_emit

    def apply(self):
        return rel.apply(ctx_env({}))

    def patched_async_finish(self, trace_ctx, ts=None, attrs=None):
        self.hook_registry.apply_hooks()
        return self.async_cls.trace_req_finish(trace_ctx, ts, attrs=attrs)


class TestApplyAsync(AsyncScaffold):
    def test_registers_after_hook_on_async_target(self):
        result = self.apply()
        self.assertTrue(result.applied)
        entries = self.hook_registry._hooks[rel.ASYNC_TARGET]
        self.assertEqual(len(entries), 1)
        self.assertIs(entries[0][0], FakeHookType.AFTER)

    def test_sync_and_async_both_registered(self):
        self.apply()
        self.assertEqual(len(self.hook_registry._hooks[rel.TARGET]), 1)
        self.assertEqual(len(self.hook_registry._hooks[rel.ASYNC_TARGET]), 1)

    def test_async_apply_is_idempotent(self):
        first = self.apply()
        second = self.apply()
        self.assertTrue(first.applied)
        self.assertTrue(second.applied)
        self.assertIn("already applied", second.note)
        self.assertEqual(len(self.hook_registry._hooks[rel.ASYNC_TARGET]), 1)


class TestHookAsync(AsyncScaffold):
    def test_emits_record_for_async_request(self):
        self.apply()
        trace_ctx = self.async_cls(rid="abcd1234")  # module_name in _init_args
        self.patched_async_finish(trace_ctx, attrs=dict(SAMPLE_ATTRS))
        self.assertEqual(len(self.records), 1)
        rec = self.records[0]
        self.assertEqual(rec["trace_id"], TRACE_ID)
        self.assertEqual(rec["x_request_id"], "abcd1234")
        self.assertEqual(rec["completion_tokens"], 5)
        self.assertEqual(rec["finish_reason"], "stop")

    def test_async_non_request_module_emits_nothing(self):
        self.apply()
        self.patched_async_finish(self.async_cls(module_name="mooncake"), attrs=SAMPLE_ATTRS)
        self.assertEqual(self.records, [])

    def test_async_tracing_disabled_emits_nothing(self):
        self.apply()
        self.patched_async_finish(self.async_cls(tracing_enable=False), attrs=SAMPLE_ATTRS)
        self.assertEqual(self.records, [])

    def test_async_broken_emitter_never_breaks_engine(self):
        def boom(rec):
            raise RuntimeError("stdout exploded")

        rel._default_emit = boom
        self.apply()
        self.patched_async_finish(self.async_cls(), attrs=SAMPLE_ATTRS)  # must not raise


class TestAsyncOptional(Scaffold):
    def test_missing_async_module_still_applies_sync(self):
        result = self.apply()
        self.assertTrue(result.applied)
        self.assertEqual(len(self.hook_registry._hooks[rel.TARGET]), 1)
        self.assertEqual(self.hook_registry._hooks.get(rel.ASYNC_TARGET, []), [])


if __name__ == "__main__":
    unittest.main()
