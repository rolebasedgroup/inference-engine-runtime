"""mm_skip_compute_hash: pin the sglang Envs *default* for
SGLANG_MM_SKIP_COMPUTE_HASH, leaving os.environ untouched.

The seam under test is the default slot: sglang's ``EnvField.get()`` reads
``os.environ`` first and falls back to ``.default`` only when the variable is
unset, so pinning the default gives a user-set env structural priority — the
feature cannot lose that race, no guard to get right. The fakes below mirror
exactly that contract (nothing else of sglang is exercised here).
"""

import os
import sys
import types
import unittest
from unittest import mock

from inference_kit import (
    features,  # noqa: F401  (registers built-ins)
    registry,
    runtime,
)


class FakeEnvField:
    """The slice of sglang's EnvField the feature touches."""

    def __init__(self, default):
        self.default = default
        self.is_set_flag = False

    def is_set(self):
        return self.is_set_flag


def the_feature():
    for feature in registry.registered():
        if feature.name == "mm_skip_compute_hash":
            return feature
    raise AssertionError("feature 'mm_skip_compute_hash' is not registered")


def ctx():
    return registry.Context(engine="sglang", argv=(), env={})


class FakeSglangEnviron(unittest.TestCase):
    """Install a fake sglang.srt.environ for the duration of one test."""

    def install_sglang_environ(self, fields):
        environ = types.ModuleType("sglang.srt.environ")
        environ.envs = types.SimpleNamespace(**fields)
        self._saved = {
            name: sys.modules.get(name) for name in ("sglang", "sglang.srt", "sglang.srt.environ")
        }
        for name in ("sglang", "sglang.srt"):
            sys.modules[name] = types.ModuleType(name)
        sys.modules["sglang.srt.environ"] = environ
        self.addCleanup(self._uninstall)

    def _uninstall(self):
        for name, module in self._saved.items():
            if module is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = module


class TestRegistration(unittest.TestCase):
    def test_declared_sglang_o2_with_derived_switch(self):
        feature = the_feature()
        self.assertEqual(feature.level, 2)
        self.assertEqual(feature.engines, frozenset({"sglang"}))
        self.assertEqual(feature.switch, "IK_MM_SKIP_COMPUTE_HASH")
        self.assertIsNone(feature.plan)

    def test_usage_documents_the_feature(self):
        from inference_kit import cli

        self.assertIn("mm_skip_compute_hash", cli.USAGE)


class TestApply(FakeSglangEnviron):
    def test_pins_default_when_env_unset(self):
        field = FakeEnvField(False)
        self.install_sglang_environ({"SGLANG_MM_SKIP_COMPUTE_HASH": field})

        result = the_feature().apply(ctx())

        self.assertTrue(result.applied)
        self.assertIs(field.default, True)
        # The whole point of the seam: the environment is not touched.
        self.assertNotIn("SGLANG_MM_SKIP_COMPUTE_HASH", os.environ)

    def test_user_set_env_wins(self):
        field = FakeEnvField(False)
        field.is_set_flag = True
        self.install_sglang_environ({"SGLANG_MM_SKIP_COMPUTE_HASH": field})

        result = the_feature().apply(ctx())

        self.assertFalse(result.applied)
        self.assertIn("user", result.note)
        self.assertIs(field.default, False)

    def test_absent_field_degrades_to_not_applied(self):
        self.install_sglang_environ({})

        result = the_feature().apply(ctx())

        self.assertFalse(result.applied)
        self.assertIn("SGLANG_MM_SKIP_COMPUTE_HASH", result.note)

    def test_sglang_not_importable_degrades_to_not_applied(self):
        self._saved = {
            name: sys.modules.get(name) for name in ("sglang", "sglang.srt", "sglang.srt.environ")
        }
        sys.modules["sglang"] = None  # import sglang -> ImportError
        self.addCleanup(self._uninstall)

        result = the_feature().apply(ctx())

        self.assertFalse(result.applied)


class TestGateChain(FakeSglangEnviron):
    """Through runtime.apply_all, the same chain every feature faces."""

    def setUp(self):
        self.field = FakeEnvField(False)
        self.install_sglang_environ({"SGLANG_MM_SKIP_COMPUTE_HASH": self.field})

    def outcomes(self, env):
        with mock.patch.object(registry, "registered", return_value=(the_feature(),)):
            return runtime.apply_all("sglang", env).outcomes[0]

    def test_ik_all_1_does_not_reach_level_2(self):
        outcome = self.outcomes({"IK_ALL": "1", "IK_WRAPPED": "1"})
        self.assertFalse(outcome.enabled)
        self.assertIs(self.field.default, False)

    def test_ik_all_2_enables_and_pins(self):
        outcome = self.outcomes({"IK_ALL": "2", "IK_WRAPPED": "1"})
        self.assertTrue(outcome.enabled)
        self.assertTrue(outcome.applied)
        self.assertIs(self.field.default, True)

    def test_switch_forces_on_regardless_of_level(self):
        outcome = self.outcomes({"IK_MM_SKIP_COMPUTE_HASH": "1", "IK_WRAPPED": "1"})
        self.assertTrue(outcome.enabled)
        self.assertIs(self.field.default, True)

    def test_unwrapped_refuses_even_when_forced(self):
        outcome = self.outcomes({"IK_MM_SKIP_COMPUTE_HASH": "1"})
        self.assertFalse(outcome.enabled)
        self.assertIn("IK_WRAPPED not set", outcome.reason)
        self.assertIs(self.field.default, False)


if __name__ == "__main__":
    unittest.main()
