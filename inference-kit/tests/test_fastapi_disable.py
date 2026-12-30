import sys
import types
import unittest
from unittest import mock

from inference_kit import registry
from inference_kit.features._observability import fastapi_disable as fd


def ctx_env(env):
    return registry.Context(engine="sglang", argv=(), env=env)


def make_fake_fastapi(with_telemetry_param=True):
    """A stand-in for fastapi.applications (same contract as test_fastapi_require_header).

    ``self._telemetry`` is a dict whose ``exclude`` defaults to None;
    NativeTelemetry holds the same dict reference and reads
    ``config["exclude"]`` per request; a match skips the whole request
    telemetry (HTTP span + fastapi.* operation spans + HTTP metrics + error
    logs).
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
            result = fd.apply(ctx_env({}))
        self.assertFalse(result.applied)
        self.assertIn("fastapi", result.note)

    def test_old_fastapi_without_telemetry_param_not_applied(self):
        install_fake_fastapi(self, with_telemetry_param=False)
        result = fd.apply(ctx_env({}))
        self.assertFalse(result.applied)
        self.assertIn("telemetry", result.note)

    def test_apply_marks_init(self):
        mod = install_fake_fastapi(self)
        result = fd.apply(ctx_env({}))
        self.assertTrue(result.applied)
        self.assertTrue(getattr(mod.FastAPI.__init__, "_ik_fastapi_disable", False))

    def test_apply_is_idempotent(self):
        mod = install_fake_fastapi(self)
        assert fd.apply(ctx_env({})).applied
        wrapped = mod.FastAPI.__init__
        second = fd.apply(ctx_env({}))
        self.assertTrue(second.applied)
        self.assertIs(mod.FastAPI.__init__, wrapped)


def isolate_fastapi_init(test):
    """Undo the ``FastAPI.__init__`` wrapper after the test (it is process-wide)."""
    from fastapi.applications import FastAPI

    test.addCleanup(setattr, FastAPI, "__init__", FastAPI.__init__)


class TestBuiltEngineApp(unittest.TestCase):
    """SGLang builds ``http_server.app`` before plugins load; handle it in place."""

    def test_engine_disabled_app_needs_no_hook(self):
        mod = install_fake_fastapi(self)
        app = engine_disabled_app(mod)
        install_fake_http_server(self, app)
        result = fd.apply(ctx_env({}))
        self.assertTrue(result.applied)
        self.assertIn("already disables telemetry", result.note)
        self.assertIsNone(app._telemetry["exclude"])
        self.assertEqual(app.handle(http_scope(headers=[TP])), "disabled")

    def test_default_app_is_gated_in_place(self):
        mod = install_fake_fastapi(self)
        app = mod.FastAPI()
        install_fake_http_server(self, app)
        result = fd.apply(ctx_env({}))
        self.assertTrue(result.applied)
        self.assertIn("gated in place", result.note)
        self.assertEqual(app.handle(http_scope()), "skipped")
        self.assertEqual(app.handle(http_scope(headers=[TP])), "skipped")

    def test_other_modes_link_is_recognised_and_kept(self):
        from inference_kit.features._observability import fastapi_require_header as frh

        mod = install_fake_fastapi(self)
        app = mod.FastAPI()
        install_fake_http_server(self, app)
        assert frh.apply(ctx_env({})).applied
        header_link = app._telemetry["exclude"]
        assert fd.apply(ctx_env({})).applied
        chained = app._telemetry["exclude"]
        self.assertEqual(chained._ik_markers, {"require_header", "disable"})
        self.assertEqual(app.handle(http_scope(headers=[TP])), "skipped")
        assert fd.apply(ctx_env({})).applied
        self.assertIs(app._telemetry["exclude"], chained)
        self.assertIs(header_link, chained.__closure__[0].cell_contents)

    def test_built_app_gate_is_idempotent(self):
        mod = install_fake_fastapi(self)
        app = mod.FastAPI()
        install_fake_http_server(self, app)
        assert fd.apply(ctx_env({})).applied
        exclude = app._telemetry["exclude"]
        result = fd.apply(ctx_env({}))
        self.assertTrue(result.applied)
        self.assertIs(app._telemetry["exclude"], exclude)
        self.assertIn("already applied", result.note)


class TestExcludeBehavior(unittest.TestCase):
    def setUp(self):
        self.mod = install_fake_fastapi(self)
        result = fd.apply(ctx_env({}))
        assert result.applied, result.note

    def test_headerless_http_request_is_excluded(self):
        app = self.mod.FastAPI()
        self.assertEqual(app.handle(http_scope()), "skipped")
        self.assertEqual(app.observed, [])

    def test_traceparent_request_is_also_excluded(self):
        # The key difference from require_header: requests with the header
        # lose FastAPI native telemetry too. The engine's own sglang server
        # span tree uses a separate tracer and is unaffected.
        app = self.mod.FastAPI()
        self.assertEqual(app.handle(http_scope(headers=[TP])), "skipped")
        self.assertEqual(app.observed, [])

    def test_lifespan_scope_passes_through(self):
        app = self.mod.FastAPI()
        self.assertEqual(app.handle({"type": "lifespan"}), "observed")

    def test_websocket_excluded(self):
        app = self.mod.FastAPI()
        bare = {"type": "websocket", "path": "/ws", "headers": []}
        self.assertEqual(app.handle(bare), "skipped")
        marked = {"type": "websocket", "path": "/ws", "headers": [TP]}
        self.assertEqual(app.handle(marked), "skipped")

    def test_existing_exclude_is_preserved(self):
        app = self.mod.FastAPI(telemetry={"exclude": lambda scope: scope.get("path") == "/skip"})
        self.assertEqual(app.handle(http_scope(path="/skip", headers=[TP])), "skipped")
        # The user exclude does not match, yet disable still skips all http.
        self.assertEqual(app.handle(http_scope(headers=[TP])), "skipped")

    def test_existing_exclude_returning_false_is_chained(self):
        app = self.mod.FastAPI(telemetry={"exclude": lambda scope: False})
        self.assertEqual(app.handle(http_scope()), "skipped")
        self.assertEqual(app.handle(http_scope(headers=[TP])), "skipped")


class TestCoexistWithRequireHeader(unittest.TestCase):
    def test_both_features_chain_exclude(self):
        # disable and require_header both applied: the OR chain skips all http.
        from inference_kit.features._observability import fastapi_require_header as frh

        mod = install_fake_fastapi(self)
        assert frh.apply(ctx_env({})).applied
        assert fd.apply(ctx_env({})).applied
        app = mod.FastAPI()
        self.assertEqual(app.handle(http_scope()), "skipped")
        self.assertEqual(app.handle(http_scope(headers=[TP])), "skipped")
        self.assertEqual(app.handle({"type": "lifespan"}), "observed")


def _integration_available():
    import importlib.util

    return all(
        importlib.util.find_spec(m) is not None for m in ("fastapi", "httpx", "opentelemetry.sdk")
    )


@unittest.skipUnless(_integration_available(), "fastapi/httpx/otel-sdk not installed")
class TestRealFastAPIIntegration(unittest.TestCase):
    """End to end with the real fastapi (>=0.142 native telemetry): zero spans,
    with or without the header."""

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

        result = fd.apply(ctx_env({}))
        assert result.applied, result.note

        from fastapi import FastAPI

        self.app = FastAPI(telemetry={"auto_configure": False, "tracer_provider": provider})

        @self.app.get("/ping")
        def ping():
            return {"ok": True}

    def test_headerless_request_produces_no_spans(self):
        from fastapi.testclient import TestClient

        with TestClient(self.app) as client:
            self.assertEqual(client.get("/ping").status_code, 200)
        self.assertEqual(len(self.exporter.get_finished_spans()), 0)

    def test_traceparent_request_produces_no_spans(self):
        from fastapi.testclient import TestClient

        with TestClient(self.app) as client:
            resp = client.get(
                "/ping",
                headers={"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"},
            )
            self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(self.exporter.get_finished_spans()), 0)


if __name__ == "__main__":
    unittest.main()
