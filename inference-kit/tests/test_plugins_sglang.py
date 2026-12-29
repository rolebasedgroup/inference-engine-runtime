import contextlib
import io
import unittest
from unittest import mock

from inference_kit import runtime
from inference_kit.plugins import sglang as sglang_plugin


class TestRegister(unittest.TestCase):
    def test_register_runs_apply_all_for_sglang(self):
        report = runtime.ApplyReport(engine="sglang", level=1, outcomes=())
        with (
            mock.patch.object(runtime, "apply_all", return_value=report) as apply_all,
            mock.patch.object(runtime, "render", return_value="") as render,
        ):
            sglang_plugin.register()

        apply_all.assert_called_once_with("sglang")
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


if __name__ == "__main__":
    unittest.main()
