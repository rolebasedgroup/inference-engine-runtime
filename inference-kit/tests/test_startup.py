import os
import sys
import tempfile
import unittest
from unittest import mock

from inference_kit import (
    _startup,
    features,  # noqa: F401  (registers features)
)
from tests.test_span_semconv import install_fake_otel

ON = {"IK_WRAPPED": "1", "IK_ENGINE": "sglang", "IK_OBSERVABILITY": "1", "IK_TRACE": "1"}


class TestMaybeRegisterStrip(unittest.TestCase):
    def setUp(self):
        from inference_kit import config_file

        # merged() caches for the process lifetime; the config-file test
        # below must not leak its level into the other gates.
        config_file._reset()
        self.addCleanup(config_file._reset)
        self.sdk = install_fake_otel(self)

    def wrapped(self):
        return getattr(self.sdk.TracerProvider.__init__, "_ik_span_semconv_strip", False)

    def strip(self, **env):
        return _startup.maybe_register_strip(env)

    def test_unwrapped_is_noop(self):
        self.assertFalse(self.strip(IK_OBSERVABILITY="1", IK_TRACE="1"))
        self.assertFalse(self.wrapped())

    def test_feature_switch_off_is_noop(self):
        self.assertFalse(self.strip(**{**ON, "IK_OBSERVABILITY": "0", "IK_ALL": "2"}))
        self.assertFalse(self.wrapped())

    def test_default_level_is_noop(self):
        self.assertFalse(self.strip(IK_WRAPPED="1", IK_ENGINE="sglang"))
        self.assertFalse(self.wrapped())

    def test_wrapped_without_engine_stamp_is_noop(self):
        # No IK_ENGINE means the launcher did not recognize the engine, so
        # engine support cannot be evaluated; stay inert.
        self.assertFalse(self.strip(IK_WRAPPED="1", IK_OBSERVABILITY="1", IK_TRACE="1"))
        self.assertFalse(self.wrapped())

    def test_engine_stamp_selects_the_engine(self):
        # observability is sglang-only; the stamp names the engine.
        self.assertFalse(self.strip(**{**ON, "IK_ENGINE": "vllm"}))
        self.assertFalse(self.wrapped())
        self.assertTrue(self.strip(**ON))

    def test_feature_on_without_trace_signal_is_noop(self):
        # Trace defaults to off; only metrics would be on, and metrics has no
        # strip processor to carry into the exporter.
        self.assertFalse(self.strip(IK_WRAPPED="1", IK_ENGINE="sglang", IK_OBSERVABILITY="1"))
        self.assertFalse(self.strip(IK_WRAPPED="1", IK_ENGINE="sglang", IK_ALL="2"))
        self.assertFalse(self.wrapped())

    def test_trace_signal_registers(self):
        self.assertTrue(self.strip(**ON))
        self.assertTrue(self.wrapped())

    def test_level_2_with_trace_signal_registers(self):
        self.assertTrue(self.strip(IK_WRAPPED="1", IK_ENGINE="sglang", IK_ALL="2", IK_TRACE="1"))
        self.assertTrue(self.wrapped())

    def test_scenario_verified_level_enables(self):
        from inference_kit import registry

        registry.define_scenario("startup_lab", ("observability",), level=2)
        self.addCleanup(registry._SCENARIOS.pop, "startup_lab", None)
        env = {
            "IK_WRAPPED": "1",
            "IK_ENGINE": "sglang",
            "IK_SCENARIO": "startup_lab",
            "IK_TRACE": "1",
        }
        self.assertTrue(self.strip(**env))
        self.assertTrue(self.wrapped())

    def test_config_file_level_enables(self):
        with tempfile.TemporaryDirectory() as root:
            path = os.path.join(root, "inferencekit.toml")
            with open(path, "w") as fh:
                fh.write("level = 2\n")
            env = {
                "IK_WRAPPED": "1",
                "IK_ENGINE": "sglang",
                "IK_TRACE": "1",
                "IK_CONFIG_FILE": path,
            }
            self.assertTrue(self.strip(**env))
            self.assertTrue(self.wrapped())

    def test_idempotent_single_processor(self):
        _startup.maybe_register_strip(ON)
        _startup.maybe_register_strip(ON)
        provider = self.sdk.TracerProvider()
        self.assertEqual(len(provider._processors), 1)

    def test_broken_otel_never_raises(self):
        with mock.patch.dict(sys.modules, {"opentelemetry.sdk.trace": None}):
            self.assertFalse(self.strip(**ON))

    def test_unsupported_engine_is_noop(self):
        # An explicit engine argument wins over the stamp (debugging hook).
        self.assertFalse(_startup.maybe_register_strip(ON, engine="vllm"))
        self.assertFalse(self.wrapped())


class TestChainSitecustomize(unittest.TestCase):
    def test_chains_next_sitecustomize_on_path(self):
        with tempfile.TemporaryDirectory() as d:
            marker = os.path.join(d, "marker.txt")
            other = os.path.join(d, "sitecustomize.py")
            with open(other, "w") as f:
                f.write(f"with open({marker!r}, 'w') as _f:\n    _f.write('chained')\n")
            with mock.patch.object(sys, "path", [d]):
                _startup.chain_next_sitecustomize("/nonexistent/sitecustomize.py")
            self.assertTrue(os.path.exists(marker))

    def test_skips_own_file(self):
        with tempfile.TemporaryDirectory() as d:
            mine = os.path.join(d, "sitecustomize.py")
            marker = os.path.join(d, "marker.txt")
            with open(mine, "w") as f:
                f.write(f"open({marker!r}, 'w').write('self')\n")
            with mock.patch.object(sys, "path", [d]):
                _startup.chain_next_sitecustomize(mine)
            self.assertFalse(os.path.exists(marker))

    def test_missing_next_is_noop(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(sys, "path", [d]):
                _startup.chain_next_sitecustomize("/nonexistent/sitecustomize.py")


class TestWheelShim(unittest.TestCase):
    def test_wheel_root_shim_is_shipped_next_to_the_package(self):
        import tomllib

        # The shim sits next to the package: the inference-kit dir in a
        # checkout, site-packages when installed from the wheel (CI). The
        # build config is only in the checkout, next to the tests.
        root = os.path.dirname(os.path.dirname(os.path.abspath(_startup.__file__)))
        self.assertTrue(os.path.isfile(os.path.join(root, "sitecustomize.py")))
        pyproject_path = os.path.join(os.path.dirname(__file__), os.pardir, "pyproject.toml")
        with open(pyproject_path, "rb") as fh:
            pyproject = tomllib.load(fh)
        included = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]
        self.assertEqual(included.get("sitecustomize.py"), "sitecustomize.py")


if __name__ == "__main__":
    unittest.main()
