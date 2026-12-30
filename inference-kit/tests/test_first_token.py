import sys
import unittest
from collections import defaultdict
from enum import Enum
from types import ModuleType, SimpleNamespace

from inference_kit import registry
from inference_kit.features._observability import first_token as ft

#: Fake perf_counter → realtime offset, mirrors global_diff_realtime_monotonic.
DIFF = 1000.0


def fake_convert(time_value):
    return int((time_value + DIFF) * 1e9)


class FakeSpan:
    def __init__(self, raise_on_event=False):
        self.events = []
        self.raise_on_event = raise_on_event

    def add_event(self, name, attributes=None, timestamp=None):
        if self.raise_on_event:
            raise RuntimeError("span exporter exploded")
        self.events.append((name, attributes, timestamp))


class FakeStats:
    """Stands in for APIServerReqTimeStats: same fields, same setter body."""

    def __init__(self, tracing_enable=True, root_span=None, created_time=0.0):
        self.trace_ctx = SimpleNamespace(tracing_enable=tracing_enable, root_span=root_span)
        self.created_time = created_time
        self.first_token_time = 0.0
        self.last_time = 0.0

    def set_first_token_time(self, ts=None):
        ts = ts if ts is not None else 12.5
        self.first_token_time = ts
        self.last_time = ts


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


def install_fake_sglang(stats_cls, hook_registry):
    """Inject the sglang module tree apply() imports; returns cleanup."""
    req_time_stats = ModuleType("sglang.srt.observability.req_time_stats")
    req_time_stats.APIServerReqTimeStats = stats_cls
    req_time_stats.convert_time_to_realtime_ns = fake_convert
    hook_module = ModuleType("sglang.srt.plugins.hook_registry")
    hook_module.HookRegistry = hook_registry
    hook_module.HookType = FakeHookType

    modules = {
        "sglang": ModuleType("sglang"),
        "sglang.srt": ModuleType("sglang.srt"),
        "sglang.srt.observability": ModuleType("sglang.srt.observability"),
        "sglang.srt.observability.req_time_stats": req_time_stats,
        "sglang.srt.plugins": ModuleType("sglang.srt.plugins"),
        "sglang.srt.plugins.hook_registry": hook_module,
    }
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
        self.stats_cls = type(
            "APIServerReqTimeStats",
            (FakeStats,),
            {"set_first_token_time": FakeStats.set_first_token_time},
        )
        self.hook_registry = make_fake_hook_registry()
        self.addCleanup(install_fake_sglang(self.stats_cls, self.hook_registry))

    def apply(self):
        return ft.apply(ctx_env({}))

    def patched_setter(self, stats, ts=None):
        self.hook_registry.apply_hooks()
        return self.stats_cls.set_first_token_time(stats, ts)


class TestApply(Scaffold):
    def test_registers_after_hook_on_target(self):
        result = self.apply()
        self.assertTrue(result.applied)
        self.assertIn(ft.TARGET, result.note)
        entries = self.hook_registry._hooks[ft.TARGET]
        self.assertEqual(len(entries), 1)
        self.assertIs(entries[0][0], FakeHookType.AFTER)

    def test_apply_is_idempotent(self):
        first = self.apply()
        second = self.apply()
        self.assertTrue(first.applied)
        self.assertTrue(second.applied)
        self.assertIn("already applied", second.note)
        self.assertEqual(len(self.hook_registry._hooks[ft.TARGET]), 1)

    def test_missing_target_method_is_not_applied(self):
        bare = type("APIServerReqTimeStats", (), {})
        sys.modules["sglang.srt.observability.req_time_stats"].APIServerReqTimeStats = bare
        result = self.apply()
        self.assertFalse(result.applied)
        self.assertIn("set_first_token_time", result.note)

    def test_missing_hook_registry_is_not_applied(self):
        del sys.modules["sglang.srt.plugins.hook_registry"]
        result = self.apply()
        self.assertFalse(result.applied)
        self.assertIn("not importable", result.note)


class TestHook(Scaffold):
    def test_event_lands_on_root_span_with_ttft(self):
        self.apply()
        span = FakeSpan()
        stats = self.stats_cls(root_span=span, created_time=10.0)
        self.patched_setter(stats, ts=12.5)

        self.assertEqual(stats.first_token_time, 12.5)  # original body intact
        self.assertEqual(len(span.events), 1)
        name, attributes, timestamp = span.events[0]
        self.assertEqual(name, "first_token")
        self.assertEqual(attributes["measurement_point"], "engine_first_token")
        self.assertAlmostEqual(attributes[ft.TTFT_ATTR], 2.5)
        self.assertEqual(timestamp, fake_convert(12.5))

    def test_tracing_disabled_emits_nothing(self):
        self.apply()
        span = FakeSpan()
        stats = self.stats_cls(tracing_enable=False, root_span=span)
        self.patched_setter(stats, ts=12.5)
        self.assertEqual(span.events, [])
        self.assertEqual(stats.first_token_time, 12.5)

    def test_root_span_none_emits_nothing(self):
        # The scheduler-process case: __getstate__ drops root_span.
        self.apply()
        stats = self.stats_cls(root_span=None)
        self.patched_setter(stats, ts=12.5)
        self.assertEqual(stats.first_token_time, 12.5)

    def test_missing_created_time_omits_ttft_attr(self):
        self.apply()
        span = FakeSpan()
        stats = self.stats_cls(root_span=span, created_time=0.0)
        self.patched_setter(stats, ts=12.5)
        _name, attributes, _ts = span.events[0]
        self.assertNotIn(ft.TTFT_ATTR, attributes)
        self.assertEqual(attributes["measurement_point"], "engine_first_token")

    def test_broken_span_never_breaks_the_engine(self):
        self.apply()
        span = FakeSpan(raise_on_event=True)
        stats = self.stats_cls(root_span=span)
        self.patched_setter(stats, ts=12.5)  # must not raise
        self.assertEqual(stats.first_token_time, 12.5)
        self.assertEqual(stats.last_time, 12.5)

    def test_hook_returns_none_keeps_original_result(self):
        self.apply()
        hook = self.hook_registry._hooks[ft.TARGET][0][1]
        stats = self.stats_cls(root_span=FakeSpan())
        sentinel = object()
        self.assertIsNone(hook(sentinel, stats))


if __name__ == "__main__":
    unittest.main()
