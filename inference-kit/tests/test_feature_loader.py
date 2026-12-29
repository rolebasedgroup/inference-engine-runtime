import contextlib
import io
import multiprocessing.popen_spawn_posix as psp
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from inference_kit import cli, feature_loader, registry
from inference_kit.plugins import sglang as sglang_plugin


class FeatureDirCase(unittest.TestCase):
    """Isolation harness.

    Plugins self-register into the module-level registry and the loader
    caches its report process-wide; both are scoped to a single test.
    """

    def setUp(self):
        self._saved = dict(registry._REGISTRY)
        feature_loader._reset()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        registry._REGISTRY.clear()
        registry._REGISTRY.update(self._saved)
        feature_loader._reset()

    def write_plugin(self, filename, name, *, text=None):
        path = self.dir / filename
        if text is None:
            text = (
                "from inference_kit import registry\n"
                "from inference_kit.engines import SGLANG\n"
                "from inference_kit.registry import Injection\n"
                "\n"
                "def plan(ctx):\n"
                f"    return Injection(env={{'{name}_ON': '1'}})\n"
                "\n"
                f"registry.register('{name}', level=1, engines=(SGLANG,),"
                " plan=plan)\n"
            )
        path.write_text(text)
        return str(path)


class TestLoadNoop(FeatureDirCase):
    def test_unset_var_is_a_noop(self):
        before = {f.name for f in registry.registered()}
        report = feature_loader.load({})
        self.assertEqual(report.dirs, ())
        self.assertEqual(report.loaded, ())
        self.assertEqual(report.failures, ())
        self.assertEqual({f.name for f in registry.registered()}, before)

    def test_blank_var_is_a_noop(self):
        report = feature_loader.load({"IK_FEATURE_DIR": "   "})
        self.assertEqual(report.dirs, ())
        self.assertEqual(report.failures, ())


class TestLoadDiscovery(FeatureDirCase):
    def test_loads_single_file_module_with_provenance(self):
        path = self.write_plugin("good.py", "good_feature")
        report = feature_loader.load({"IK_FEATURE_DIR": str(self.dir)})
        self.assertEqual(len(report.loaded), 1)
        self.assertEqual(report.loaded[0].path, path)
        self.assertEqual(report.loaded[0].features, ("good_feature",))
        self.assertEqual(report.provenance["good_feature"], path)
        self.assertEqual(report.failures, ())
        self.assertEqual(registry._REGISTRY["good_feature"].level, 1)

    def test_loads_package_with_relative_imports(self):
        pkg = self.dir / "pkga"
        pkg.mkdir()
        (pkg / "__init__.py").write_text(
            "from inference_kit import registry\n"
            "from inference_kit.engines import SGLANG\n"
            "from inference_kit.registry import Injection\n"
            "from . import helper\n"
            "\n"
            "def plan(ctx):\n"
            "    return Injection(note=helper.SUFFIX)\n"
            "\n"
            "registry.register('pkg_' + helper.SUFFIX, level=1,"
            " engines=(SGLANG,), plan=plan)\n"
        )
        (pkg / "helper.py").write_text("SUFFIX = 'feature'\n")
        report = feature_loader.load({"IK_FEATURE_DIR": str(self.dir)})
        self.assertEqual(report.loaded[0].features, ("pkg_feature",))
        self.assertEqual(report.failures, ())

    def test_underscore_and_hidden_entries_are_skipped(self):
        (self.dir / "_helper.py").write_text("raise RuntimeError('must not run')\n")
        (self.dir / ".hidden.py").write_text("raise RuntimeError('must not run')\n")
        (self.dir / "data").mkdir()  # no __init__.py: not an entry
        report = feature_loader.load({"IK_FEATURE_DIR": str(self.dir)})
        self.assertEqual(report.loaded, ())
        self.assertEqual(report.failures, ())

    def test_entries_are_sorted_within_a_directory(self):
        self.write_plugin("zeta.py", "zeta_feature")
        self.write_plugin("alpha.py", "alpha_feature")
        report = feature_loader.load({"IK_FEATURE_DIR": str(self.dir)})
        self.assertEqual(
            [p.path for p in report.loaded],
            [str(self.dir / "alpha.py"), str(self.dir / "zeta.py")],
        )

    def test_multiple_dirs_preserve_order_and_isolate_failures(self):
        with tempfile.TemporaryDirectory() as other:
            self.write_plugin("good.py", "good_feature")
            (Path(other) / "broken.py").write_text("this is not python(\n")
            report = feature_loader.load(
                {"IK_FEATURE_DIR": os.pathsep.join([str(self.dir), other])}
            )
            self.assertEqual(report.dirs, (str(self.dir), other))
            self.assertEqual(len(report.loaded), 1)
            self.assertEqual(len(report.failures), 1)
            self.assertIn("broken.py", report.failures[0].path)


class TestLoadFailures(FeatureDirCase):
    def test_syntax_error_does_not_stop_later_modules(self):
        self.write_plugin("a_broken.py", "unused", text="this is not python(\n")
        path = self.write_plugin("b_good.py", "good_feature")
        report = feature_loader.load({"IK_FEATURE_DIR": str(self.dir)})
        self.assertEqual(len(report.loaded), 1)
        self.assertEqual(report.loaded[0].path, path)
        self.assertEqual(len(report.failures), 1)
        self.assertIn("SyntaxError", report.failures[0].error)

    def test_module_registering_nothing_is_a_failure(self):
        self.write_plugin("noop.py", "unused", text="# registers nothing\n")
        report = feature_loader.load({"IK_FEATURE_DIR": str(self.dir)})
        self.assertEqual(report.loaded, ())
        self.assertEqual(len(report.failures), 1)
        self.assertIn("registered no features", report.failures[0].error)

    def test_relative_path_is_rejected(self):
        report = feature_loader.load({"IK_FEATURE_DIR": "rel/plugins"})
        self.assertEqual(report.loaded, ())
        self.assertEqual(len(report.failures), 1)
        self.assertIn("not an absolute path", report.failures[0].error)

    def test_missing_directory_is_rejected(self):
        report = feature_loader.load({"IK_FEATURE_DIR": "/nonexistent/ik-plugins"})
        self.assertEqual(report.loaded, ())
        self.assertEqual(len(report.failures), 1)
        self.assertIn("not a directory", report.failures[0].error)

    def test_unlistable_directory_is_a_failure_not_a_crash(self):
        # isdir can pass while listdir fails (0700 dir on a shared cluster,
        # a race with a volume mount) — the launcher must never die on it.
        with mock.patch.object(
            feature_loader, "_discover", side_effect=OSError("permission denied")
        ) as discover:
            report = feature_loader.load({"IK_FEATURE_DIR": str(self.dir)})
        discover.assert_called_once_with(str(self.dir))
        self.assertEqual(report.loaded, ())
        self.assertEqual(len(report.failures), 1)
        self.assertIn("permission denied", report.failures[0].error)

    def test_reserved_feature_name_is_rejected(self):
        self.write_plugin("reserved.py", "all")
        report = feature_loader.load({"IK_FEATURE_DIR": str(self.dir)})
        self.assertEqual(report.loaded, ())
        self.assertEqual(len(report.failures), 1)
        self.assertIn("reserved", report.failures[0].error)

    def test_collision_with_existing_feature_is_isolated(self):
        from inference_kit import features  # noqa: F401  (registers builtins)

        self.write_plugin("clone.py", "python_pipe_size")
        report = feature_loader.load({"IK_FEATURE_DIR": str(self.dir)})
        self.assertEqual(report.loaded, ())
        self.assertEqual(len(report.failures), 1)
        self.assertIn("already registered", report.failures[0].error)
        self.assertIn("python_pipe_size", registry._REGISTRY)  # builtin intact


class TestLoadDiscipline(FeatureDirCase):
    def test_load_is_idempotent_within_a_process(self):
        self.write_plugin("good.py", "good_feature")
        env = {"IK_FEATURE_DIR": str(self.dir)}
        first = feature_loader.load(env)
        second = feature_loader.load(env)
        self.assertIs(first, second)
        # A re-import would have raised "already registered" and turned
        # into a failure; the cached report proves it never re-ran.
        self.assertEqual(first.failures, ())

    def test_feature_dir_is_never_added_to_sys_path(self):
        self.write_plugin("sglang.py", "shadow_feature")
        sys_path_before = list(sys.path)
        feature_loader.load({"IK_FEATURE_DIR": str(self.dir)})
        self.assertEqual(sys.path, sys_path_before)
        self.assertNotIn("sglang", sys.modules)
        self.assertIn("shadow_feature", registry._REGISTRY)


class TestCliIntegration(FeatureDirCase):
    def _run(self, argv, env):
        err = io.StringIO()
        code = None
        with (
            mock.patch.object(sys, "argv", ["inferencekit"] + argv),
            mock.patch.dict(os.environ, env, clear=True),
            contextlib.redirect_stderr(err),
            mock.patch.object(os, "execvpe"),
        ):
            try:
                cli.main()
            except SystemExit as exc:
                code = exc.code
        return err.getvalue(), code

    def test_dry_run_renders_plugin_feature_and_section(self):
        self.write_plugin("good.py", "good_feature")
        text, code = self._run(
            ["sglang", "serve", "--model-path", "m"],
            {
                "IK_ALL": "1",
                "IK_DRY_RUN": "1",
                "IK_FEATURE_DIR": str(self.dir),
            },
        )
        self.assertEqual(code, 0)
        self.assertIn("good_feature (feature plugin: good.py)", text)
        self.assertIn("(feature plugin: good.py)  level=1", text)
        self.assertIn("FEATURE PLUGINS", text)
        # Whitespace-normalized: _wrap folds the FEATURE PLUGINS head onto a
        # continuation line when the temp dir path is long (darwin), so the
        # assertion must not depend on terminal width.
        self.assertIn(f"{self.dir}: 1 loaded (good_feature)", " ".join(text.split()))
        self.assertIn("good_feature_ON=1", text)

    def test_plugin_failure_prints_summary_even_when_plan_is_noop(self):
        (self.dir / "broken.py").write_text("this is not python(\n")
        text, _ = self._run(
            ["sglang", "serve"],
            {"IK_FEATURE_DIR": str(self.dir)},
        )
        self.assertIn("FEATURE PLUGINS", text)
        self.assertIn("failed:", text)
        self.assertIn("broken.py", text)

    def test_unrecognized_command_does_not_load_plugins(self):
        self.write_plugin("never.py", "never_seen")
        text, _ = self._run(
            ["./run.sh"],
            {"IK_FEATURE_DIR": str(self.dir), "IK_ALL": "1"},
        )
        self.assertNotIn("FEATURE PLUGINS", text)
        self.assertNotIn("never_seen", {f.name for f in registry.registered()})

    def test_unset_feature_dir_prints_no_plugins_section(self):
        text, _ = self._run(["sglang", "serve"], {"IK_ALL": "1", "IK_DRY_RUN": "1"})
        self.assertNotIn("FEATURE PLUGINS", text)

    def test_feature_dir_is_documented_in_usage(self):
        self.assertIn("IK_FEATURE_DIR", cli.USAGE)


class TestSglangPluginIntegration(FeatureDirCase):
    def setUp(self):
        super().setUp()
        # register() runs the real apply pipeline: with IK_ALL=1 the
        # python_pipe_size probe succeeds on Linux and wraps
        # popen_spawn_posix.Popen._launch for the rest of the process, so
        # every later test module would inherit a wrapped baseline and
        # read "already applied". Restore the pristine launch. (macOS
        # never sees this: F_SETPIPE_SZ is Linux-only, the probe fails
        # there and nothing gets installed.)
        self._launch = psp.Popen._launch
        self.addCleanup(setattr, psp.Popen, "_launch", self._launch)

    APPLY_PLUGIN = (
        "from inference_kit import registry\n"
        "from inference_kit.engines import SGLANG\n"
        "from inference_kit.registry import ApplyResult\n"
        "\n"
        "def apply(ctx):\n"
        "    return ApplyResult(applied=True, note='demo applied')\n"
        "\n"
        "registry.register('demo_apply', level=1, engines=(SGLANG,),"
        " apply=apply)\n"
    )

    def test_wrapped_launch_imports_and_applies_plugin_features(self):
        self.write_plugin("demo_apply.py", "demo_apply", text=self.APPLY_PLUGIN)
        err = io.StringIO()
        env = {"IK_ALL": "1", "IK_WRAPPED": "1", "IK_FEATURE_DIR": str(self.dir)}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            contextlib.redirect_stderr(err),
        ):
            sglang_plugin.register()
        self.assertIn(
            "[inference-kit] demo_apply: applied — demo applied",
            err.getvalue(),
        )

    def test_unwrapped_launch_never_imports_plugins(self):
        self.write_plugin("demo_apply.py", "demo_apply", text=self.APPLY_PLUGIN)
        err = io.StringIO()
        env = {"IK_FEATURE_DIR": str(self.dir)}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            contextlib.redirect_stderr(err),
        ):
            sglang_plugin.register()
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn("demo_apply", {f.name for f in registry.registered()})


if __name__ == "__main__":
    unittest.main()
