import contextlib
import io
import os
import sys
import unittest
from unittest import mock

from inference_kit import cli


class TestWrapperMarker(unittest.TestCase):
    def _exec(self, argv, env=None):
        err = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["inferencekit"] + argv),
            mock.patch.dict(os.environ, env or {}, clear=True),
            contextlib.redirect_stderr(err),
            mock.patch.object(os, "execvpe") as execvpe,
        ):
            cli.main()
        return execvpe.call_args[0][2]

    def test_recognized_engine_gets_the_marker(self):
        env = self._exec(["sglang", "serve", "--model-path", "m"], {"IK_ALL": "1"})
        self.assertEqual(env.get("IK_WRAPPED"), "1")

    def test_recognized_python_m_form_gets_the_marker(self):
        env = self._exec(["python", "-m", "sglang.launch_server"], {"IK_ALL": "1"})
        self.assertEqual(env.get("IK_WRAPPED"), "1")

    def test_unrecognized_command_gets_no_marker(self):
        env = self._exec(["./run.sh"], {"IK_ALL": "1"})
        self.assertNotIn("IK_WRAPPED", env)

    def test_marker_overrides_a_user_preset_value(self):
        env = self._exec(["sglang", "serve"], {"IK_ALL": "1", "IK_WRAPPED": "0"})
        self.assertEqual(env["IK_WRAPPED"], "1")

    def test_marker_is_documented_in_usage(self):
        self.assertIn("IK_WRAPPED", cli.USAGE)

    def test_every_registered_feature_is_documented_in_usage(self):
        from inference_kit import (
            features,  # noqa: F401  (registers on import)
            registry,
        )

        for feature in registry.registered():
            with self.subTest(feature=feature.name):
                self.assertIn(feature.name, cli.USAGE)


if __name__ == "__main__":
    unittest.main()
