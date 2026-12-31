import contextlib
import io
import os
import tempfile
import unittest
from unittest import mock

from inference_kit import config_file, runtime
from inference_kit.plugins import sglang as sglang_plugin


class TestRegister(unittest.TestCase):
    def test_register_runs_apply_all_for_sglang(self):
        report = runtime.ApplyReport(engine="sglang", level=1, outcomes=())
        with (
            mock.patch.object(runtime, "apply_all", return_value=report) as apply_all,
            mock.patch.object(runtime, "render", return_value="") as render,
        ):
            sglang_plugin.register()

        apply_all.assert_called_once_with("sglang", env=mock.ANY)
        render.assert_called_once_with(report)

    def test_register_writes_rendered_lines_to_stderr(self):
        report = runtime.ApplyReport(engine="sglang", level=1, outcomes=())
        err = io.StringIO()
        with (
            mock.patch.object(runtime, "apply_all", return_value=report),
            mock.patch.object(runtime, "render", return_value="[inference-kit] x: applied — ok\n"),
            contextlib.redirect_stderr(err),
        ):
            sglang_plugin.register()

        self.assertEqual(err.getvalue(), "[inference-kit] x: applied — ok\n")

    def test_register_prints_nothing_when_nothing_enabled(self):
        report = runtime.ApplyReport(engine="sglang", level=0, outcomes=())
        err = io.StringIO()
        with (
            mock.patch.object(runtime, "apply_all", return_value=report),
            mock.patch.object(runtime, "render", return_value=""),
            contextlib.redirect_stderr(err),
        ):
            sglang_plugin.register()

        self.assertEqual(err.getvalue(), "")


class TestRegisterConfigFile(unittest.TestCase):
    def setUp(self):
        config_file._reset()
        self.addCleanup(config_file._reset)

    def _register(self, environ):
        report = runtime.ApplyReport(engine="sglang", level=0, outcomes=())
        captured = {}
        err = io.StringIO()

        def fake_apply_all(engine, env=None):
            captured["env"] = env
            return report

        with (
            mock.patch.object(runtime, "apply_all", side_effect=fake_apply_all),
            mock.patch.object(runtime, "render", return_value=""),
            mock.patch.dict(os.environ, environ, clear=True),
            contextlib.redirect_stderr(err),
        ):
            sglang_plugin.register()
        return captured["env"], err.getvalue()

    def test_wrapped_uses_inherited_env_silently(self):
        # The launcher already merged file values into the inherited env;
        # a now-broken file must be silent and change nothing.
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ik.toml")
            with open(path, "w") as fh:
                fh.write("level = \n")  # invalid TOML
            env, err = self._register({"IK_WRAPPED": "1", "IK_ALL": "1", "IK_CONFIG_FILE": path})
        self.assertEqual(env.get("IK_ALL"), "1")
        self.assertEqual(err, "")

    def test_unwrapped_reads_the_file_and_warns_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "ik.toml")
            with open(path, "w") as fh:
                fh.write("level = 1\n")
            env, _ = self._register({"IK_CONFIG_FILE": path})
            self.assertEqual(env.get("IK_ALL"), "1")
        # second register() in the same process: cached, no re-read
        env2, _ = self._register({"IK_CONFIG_FILE": path})
        self.assertEqual(env2.get("IK_ALL"), "1")


if __name__ == "__main__":
    unittest.main()
