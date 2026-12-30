import sys
import types
import unittest
from unittest import mock

from inference_kit import registry
from inference_kit.features._observability import fastapi_require_header as frh


def ctx_env(env):
    return registry.Context(engine="sglang", argv=(), env=env)


def make_fake_fastapi(with_telemetry_param=True):
    """A stand-in for fastapi.applications.

    The constructor contract mirrors the real source (fastapi 0.142.2
    applications.py:1033-1045): ``self._telemetry`` is a dict whose
    ``exclude`` defaults to None; a user ``telemetry=`` overrides the
    default; NativeTelemetry holds the same dict reference and reads
    ``config["exclude"]`` per request (_asgi.py:227), and a match skips the
    whole request telemetry.
    """
    mod = types.ModuleType("fastapi.applications")

    class FastAPI:
        def __init__(self, *, telemetry=None, **kwargs):
            self._telemetry = {
                "tracing": True,
                "metrics": True,
                "logs": True,
                "operation_spans": True,
                "exclude": None,
                **(telemetry if telemetry is not None else {}),
            }
            self.observed = []

        def handle(self, scope):
            """Mimic NativeTelemetry: enabled() reads the flags per request, then exclude."""
            config = self._telemetry
            if not any(config[f] for f in ("tracing", "metrics", "logs")):
                return "disabled"
            if config["exclude"] is not None and config["exclude"](scope):
                return "skipped"
            self.observed.append(scope.get("path"))
            return "observed"

    if not with_telemetry_param:
        # Older FastAPI: no native telemetry, so the signature probe must report NOT applied.
        class FastAPI:  # noqa: F811
            def __init__(self, **kwargs):
                pass

    mod.FastAPI = FastAPI
    return mod


def install_fake_fastapi(test, with_telemetry_param=True):
    mod = make_fake_fastapi(with_telemetry_param)
    modules = {
        "fastapi": types.ModuleType("fastapi"),
        "fastapi.applications": mod,
    }
    patcher = mock.patch.dict(sys.modules, modules)
    patcher.start()
    test.addCleanup(patcher.stop)
    return mod


def install_fake_http_server(test, app):
    """Pretend SGLang's http_server is already imported with ``app`` built."""
    module = types.ModuleType("sglang.srt.entrypoints.http_server")
    module.app = app
    patcher = mock.patch.dict(sys.modules, {module.__name__: module})
    patcher.start()
    test.addCleanup(patcher.stop)


def engine_disabled_app(mod):
    """SGLang >= v0.5.22 builds its app with every native signal off."""
    return mod.FastAPI(
        telemetry={"tracing": False, "metrics": False, "logs": False, "exclude": None}
    )


def http_scope(path="/v1/chat/completions", headers=()):
    return {"type": "http", "path": path, "headers": list(headers)}


TP = (b"traceparent", b"00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01")


class TestApply(unittest.TestCase):
    def test_missing_fastapi_reports_not_applied(self):
        with mock.patch.dict(sys.modules, {"fastapi.applications": None}):
            result = frh.apply(ctx_env({}))
        self.assertFalse(result.applied)
        self.assertIn("fastapi", result.note)

    def test_old_fastapi_without_telemetry_param_not_applied(self):
        install_fake_fastapi(self, with_telemetry_param=False)
        result = frh.apply(ctx_env({}))
        self.assertFalse(result.applied)
        self.assertIn("telemetry", result.note)

    def test_apply_marks_init(self):
        mod = install_fake_fastapi(self)
        result = frh.apply(ctx_env({}))
        self.assertTrue(result.applied)
        self.assertTrue(getattr(mod.FastAPI.__init__, "_ik_fastapi_require_header", False))

    def test_apply_is_idempotent(self):
        mod = install_fake_fastapi(self)
        assert frh.apply(ctx_env({})).applied
        wrapped = mod.FastAPI.__init__
        second = frh.apply(ctx_env({}))
        self.assertTrue(second.applied)
        self.assertIs(mod.FastAPI.__init__, wrapped)


def isolate_fastapi_init(test):
    """Undo the ``FastAPI.__init__`` wrapper after the test (it is process-wide)."""
    from fastapi.applications import FastAPI

    test.addCleanup(setattr, FastAPI, "__init__", FastAPI.__init__)


class TestBuiltEngineApp(unittest.TestCase):
    """SGLang builds ``http_server.app`` before plugins load; gate it in place."""

    def test_engine_disabled_app_is_re_enabled_for_headered_requests(self):
        mod = install_fake_fastapi(self)
        app = engine_disabled_app(mod)
        install_fake_http_server(self, app)
        result = frh.apply(ctx_env({}))
        self.assertTrue(result.applied)
        self.assertIn("gated in place", result.note)
        self.assertEqual(app.handle(http_scope()), "skipped")
        self.assertEqual(app.handle(http_scope(headers=[TP])), "observed")

    def test_default_app_keeps_its_flags_and_gets_the_gate(self):
        mod = install_fake_fastapi(self)
        app = mod.FastAPI()
        install_fake_http_server(self, app)
        assert frh.apply(ctx_env({})).applied
        self.assertEqual(app.handle(http_scope()), "skipped")
        self.assertEqual(app.handle(http_scope(headers=[TP])), "observed")

    def test_other_modes_link_is_recognised_and_kept(self):
        from inference_kit.features._observability import fastapi_disable as fd

        mod = install_fake_fastapi(self)
        app = engine_disabled_app(mod)
        install_fake_http_server(self, app)
        assert fd.apply(ctx_env({})).applied
        # off mode found the engine-disabled shape: no link of its own yet.
        assert frh.apply(ctx_env({})).applied
        self.assertEqual(app._telemetry["exclude"]._ik_markers, {"require_header"})
        self.assertEqual(app.handle(http_scope(headers=[TP])), "observed")

    def test_built_app_gate_is_idempotent(self):
        mod = install_fake_fastapi(self)
        app = engine_disabled_app(mod)
        install_fake_http_server(self, app)
        assert frh.apply(ctx_env({})).applied
        exclude = app._telemetry["exclude"]
        result = frh.apply(ctx_env({}))
        self.assertTrue(result.applied)
        self.assertIs(app._telemetry["exclude"], exclude)
        self.assertIn("already applied", result.note)

    def test_apps_built_later_are_still_gated(self):
        mod = install_fake_fastapi(self)
        install_fake_http_server(self, engine_disabled_app(mod))
        assert frh.apply(ctx_env({})).applied
        later = mod.FastAPI()
        self.assertEqual(later.handle(http_scope()), "skipped")
        self.assertEqual(later.handle(http_scope(headers=[TP])), "observed")


class TestExcludeBehavior(unittest.TestCase):
    def setUp(self):
        self.mod = install_fake_fastapi(self)
        result = frh.apply(ctx_env({}))
        assert result.applied, result.note

    def test_headerless_http_request_is_excluded(self):
        app = self.mod.FastAPI()
        self.assertEqual(app.handle(http_scope()), "skipped")
        self.assertEqual(app.observed, [])

    def test_traceparent_request_passes(self):
        app = self.mod.FastAPI()
        self.assertEqual(app.handle(http_scope(headers=[TP])), "observed")

    def test_empty_traceparent_value_counts_as_headerless(self):
        app = self.mod.FastAPI()
        scope = http_scope(headers=[(b"traceparent", b"")])
        self.assertEqual(app.handle(scope), "skipped")

    def test_whitespace_traceparent_value_counts_as_headerless(self):
        app = self.mod.FastAPI()
        scope = http_scope(headers=[(b"traceparent", b"   ")])
        self.assertEqual(app.handle(scope), "skipped")

    def test_tracestate_only_counts_as_headerless(self):
        app = self.mod.FastAPI()
        scope = http_scope(headers=[(b"tracestate", b"vendor=value")])
        self.assertEqual(app.handle(scope), "skipped")

    def test_header_name_match_is_case_insensitive(self):
        app = self.mod.FastAPI()
        scope = http_scope(headers=[(b"TraceParent", TP[1])])
        self.assertEqual(app.handle(scope), "observed")

    def test_lifespan_scope_passes_through(self):
        app = self.mod.FastAPI()
        self.assertEqual(app.handle({"type": "lifespan"}), "observed")

    def test_websocket_gated_like_http(self):
        app = self.mod.FastAPI()
        bare = {"type": "websocket", "path": "/ws", "headers": []}
        self.assertEqual(app.handle(bare), "skipped")
        marked = {"type": "websocket", "path": "/ws", "headers": [TP]}
        self.assertEqual(app.handle(marked), "observed")

    def test_existing_exclude_is_preserved(self):
        app = self.mod.FastAPI(telemetry={"exclude": lambda scope: scope.get("path") == "/skip"})
        # The user exclude matches: skipped even with the header.
        self.assertEqual(app.handle(http_scope(path="/skip", headers=[TP])), "skipped")
        # User exclude does not match + header present: telemetry runs.
        self.assertEqual(app.handle(http_scope(headers=[TP])), "observed")
        # User exclude does not match + headerless: the gate skips it.
        self.assertEqual(app.handle(http_scope()), "skipped")

    def test_existing_exclude_returning_false_is_chained(self):
        app = self.mod.FastAPI(telemetry={"exclude": lambda scope: False})
        self.assertEqual(app.handle(http_scope()), "skipped")
        self.assertEqual(app.handle(http_scope(headers=[TP])), "observed")


def _integration_available():
    import importlib.util

    return all(
        importlib.util.find_spec(m) is not None for m in ("fastapi", "httpx", "opentelemetry.sdk")
    )


@unittest.skipUnless(_integration_available(), "fastapi/httpx/otel-sdk not installed")
class TestRealEngineDisabledApp(unittest.TestCase):
    """SGLang >= v0.5.22 shape: the app exists with every signal off before apply."""

    def setUp(self):
        isolate_fastapi_init(self)
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
            InMemorySpanExporter,
        )

        self.exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))

        from fastapi import FastAPI

        # Same constructor SGLang uses, plus an explicit provider (the OTel
        # global provider can be set only once per process).
        self.app = FastAPI(
            telemetry={
                "auto_configure": False,
                "tracer_provider": provider,
                "tracing": False,
                "metrics": False,
                "logs": False,
            }
        )

        @self.app.get("/ping")
        def ping():
            return {"ok": True}

        install_fake_http_server(self, self.app)
        result = frh.apply(ctx_env({}))
        assert result.applied, result.note

    def test_headerless_request_produces_no_spans(self):
        from fastapi.testclient import TestClient

        with TestClient(self.app) as client:
            self.assertEqual(client.get("/ping").status_code, 200)
        self.assertEqual(len(self.exporter.get_finished_spans()), 0)

    def test_traceparent_request_produces_spans(self):
        from fastapi.testclient import TestClient

        with TestClient(self.app) as client:
            resp = client.get(
                "/ping",
                headers={"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"},
            )
            self.assertEqual(resp.status_code, 200)
        spans = self.exporter.get_finished_spans()
        self.assertTrue(any(s.name.startswith("GET") for s in spans), [s.name for s in spans])


@unittest.skipUnless(_integration_available(), "fastapi/httpx/otel-sdk not installed")
class TestRealFastAPIIntegration(unittest.TestCase):
    """End to end with the real fastapi (>=0.142 native telemetry): zero spans
    when headerless, spans when the header is present.

    The repository has zero runtime dependencies, so this class only runs
    where fastapi/httpx/opentelemetry-sdk are installed (an integration venv
    or an optional CI layer); the stub tests cover the logic contract.
    """

    def setUp(self):
        isolate_fastapi_init(self)
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
            InMemorySpanExporter,
        )

        self.exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(self.exporter))

        result = frh.apply(ctx_env({}))
        assert result.applied, result.note

        from fastapi import FastAPI

        # Explicit provider: FastAPI prefers config's tracer_provider and
        # leaves the global one alone (the OTel global provider can be set
        # only once per process).
        self.app = FastAPI(telemetry={"auto_configure": False, "tracer_provider": provider})

        @self.app.get("/ping")
        def ping():
            return {"ok": True}

    def test_headerless_request_produces_no_spans(self):
        from fastapi.testclient import TestClient

        with TestClient(self.app) as client:
            self.assertEqual(client.get("/ping").status_code, 200)
        self.assertEqual(len(self.exporter.get_finished_spans()), 0)

    def test_traceparent_request_produces_spans(self):
        from fastapi.testclient import TestClient

        with TestClient(self.app) as client:
            resp = client.get(
                "/ping",
                headers={"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"},
            )
            self.assertEqual(resp.status_code, 200)
        spans = self.exporter.get_finished_spans()
        self.assertTrue(spans)
        self.assertTrue(any(s.name.startswith("GET") for s in spans))


if __name__ == "__main__":
    unittest.main()
