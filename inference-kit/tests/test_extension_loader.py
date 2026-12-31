import contextlib
import io
import multiprocessing.popen_spawn_posix as psp
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from inference_kit import cli, config_file, extension_loader, registry
from inference_kit.plugins import sglang as sglang_plugin


class ExtensionDirCase(unittest.TestCase):
    """Isolation harness.

    Extensions self-register into the module-level registry and the loader
    caches its report process-wide; both are scoped to a single test.
    config_file.merged() added a third process-wide cache (register()
    consults it), so it resets here too.
    """

    def setUp(self):
        self._saved = dict(registry._REGISTRY)
        self._saved_scenarios = dict(registry._SCENARIOS)
        extension_loader._reset()
        config_file._reset()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        registry._REGISTRY.clear()
        registry._REGISTRY.update(self._saved)
        registry._SCENARIOS.clear()
        registry._SCENARIOS.update(self._saved_scenarios)
        extension_loader._reset()
        config_file._reset()

    def write_extension(self, filename, name, *, text=None):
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


class TestLoadNoop(ExtensionDirCase):
    def test_unset_var_is_a_noop(self):
        before = {f.name for f in registry.registered()}
        report = extension_loader.load({})
        self.assertEqual(report.dirs, ())
        self.assertEqual(report.loaded, ())
        self.assertEqual(report.failures, ())
        self.assertEqual({f.name for f in registry.registered()}, before)

    def test_blank_var_is_a_noop(self):
        report = extension_loader.load({"IK_EXTENSION_DIR": "   "})
        self.assertEqual(report.dirs, ())
        self.assertEqual(report.failures, ())


class TestLoadDiscovery(ExtensionDirCase):
    def test_loads_single_file_module_with_provenance(self):
        path = self.write_extension("good.py", "good_feature")
        report = extension_loader.load({"IK_EXTENSION_DIR": str(self.dir)})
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
        report = extension_loader.load({"IK_EXTENSION_DIR": str(self.dir)})
        self.assertEqual(report.loaded[0].features, ("pkg_feature",))
        self.assertEqual(report.failures, ())

    def test_underscore_and_hidden_entries_are_skipped(self):
        (self.dir / "_helper.py").write_text("raise RuntimeError('must not run')\n")
        (self.dir / ".hidden.py").write_text("raise RuntimeError('must not run')\n")
        (self.dir / "data").mkdir()  # no __init__.py: not an entry
        report = extension_loader.load({"IK_EXTENSION_DIR": str(self.dir)})
        self.assertEqual(report.loaded, ())
        self.assertEqual(report.failures, ())

    def test_entries_are_sorted_within_a_directory(self):
        self.write_extension("zeta.py", "zeta_feature")
        self.write_extension("alpha.py", "alpha_feature")
        report = extension_loader.load({"IK_EXTENSION_DIR": str(self.dir)})
        self.assertEqual(
            [p.path for p in report.loaded],
            [str(self.dir / "alpha.py"), str(self.dir / "zeta.py")],
        )

    def test_multiple_dirs_preserve_order_and_isolate_failures(self):
        with tempfile.TemporaryDirectory() as other:
            self.write_extension("good.py", "good_feature")
            (Path(other) / "broken.py").write_text("this is not python(\n")
            report = extension_loader.load(
                {"IK_EXTENSION_DIR": os.pathsep.join([str(self.dir), other])}
            )
            self.assertEqual(report.dirs, (str(self.dir), other))
            self.assertEqual(len(report.loaded), 1)
            self.assertEqual(len(report.failures), 1)
            self.assertIn("broken.py", report.failures[0].path)


class TestLoadFailures(ExtensionDirCase):
    def test_syntax_error_does_not_stop_later_modules(self):
        self.write_extension("a_broken.py", "unused", text="this is not python(\n")
        path = self.write_extension("b_good.py", "good_feature")
        report = extension_loader.load({"IK_EXTENSION_DIR": str(self.dir)})
        self.assertEqual(len(report.loaded), 1)
        self.assertEqual(report.loaded[0].path, path)
        self.assertEqual(len(report.failures), 1)
        self.assertIn("SyntaxError", report.failures[0].error)

    def test_scenario_only_module_is_loaded_not_a_failure(self):
        # An extension that only defines scenario presets is an extension: it
        # feeds the registry through the same import channel, just the scenario
        # half of it. LoadedExtension.features stays empty — features are the
        # only thing provenance accounts for.
        path = self.write_extension(
            "presets.py",
            "unused",
            text=(
                "from inference_kit import registry\n"
                "registry.define_scenario('lab', ['python_pipe_size'], level=1)\n"
            ),
        )
        report = extension_loader.load({"IK_EXTENSION_DIR": str(self.dir)})
        self.assertEqual(report.failures, ())
        self.assertEqual(len(report.loaded), 1)
        self.assertEqual(report.loaded[0].path, path)
        self.assertEqual(report.loaded[0].features, ())
        self.assertEqual(report.provenance, {})
        self.assertIn("lab", registry._SCENARIOS)

    def test_module_registering_nothing_is_a_failure(self):
        self.write_extension("noop.py", "unused", text="# registers nothing\n")
        report = extension_loader.load({"IK_EXTENSION_DIR": str(self.dir)})
        self.assertEqual(report.loaded, ())
        self.assertEqual(len(report.failures), 1)
        self.assertIn("registered no features or scenarios", report.failures[0].error)

    def test_relative_path_is_rejected(self):
        report = extension_loader.load({"IK_EXTENSION_DIR": "rel/plugins"})
        self.assertEqual(report.loaded, ())
        self.assertEqual(len(report.failures), 1)
        self.assertIn("not an absolute path", report.failures[0].error)

    def test_missing_directory_is_rejected(self):
        report = extension_loader.load({"IK_EXTENSION_DIR": "/nonexistent/ik-plugins"})
        self.assertEqual(report.loaded, ())
        self.assertEqual(len(report.failures), 1)
        self.assertIn("not a directory", report.failures[0].error)

    def test_unlistable_directory_is_a_failure_not_a_crash(self):
        # isdir can pass while listdir fails (0700 dir on a shared cluster,
        # a race with a volume mount) — the launcher must never die on it.
        with mock.patch.object(
            extension_loader, "_discover", side_effect=OSError("permission denied")
        ) as discover:
            report = extension_loader.load({"IK_EXTENSION_DIR": str(self.dir)})
        discover.assert_called_once_with(str(self.dir))
        self.assertEqual(report.loaded, ())
        self.assertEqual(len(report.failures), 1)
        self.assertIn("permission denied", report.failures[0].error)

    def test_reserved_feature_name_is_rejected(self):
        self.write_extension("reserved.py", "all")
        report = extension_loader.load({"IK_EXTENSION_DIR": str(self.dir)})
        self.assertEqual(report.loaded, ())
        self.assertEqual(len(report.failures), 1)
        self.assertIn("reserved", report.failures[0].error)

    def test_failed_import_leaves_zero_residue(self):
        # Half-executed module: registers a feature and a scenario, then
        # raises. The registry must roll back both (spec §3.1) — a ghost
        # feature that still gates on would look in-tree in the Summary.
        self.write_extension(
            "half.py",
            "unused",
            text=(
                "from inference_kit import registry\n"
                "registry.register(\n"
                "    'half', level=1, engines=('sglang',),\n"
                "    plan=lambda ctx: registry.Injection(),\n"
                ")\n"
                "registry.define_scenario('half_scen', ('half',), level=1)\n"
                "raise RuntimeError('boom')\n"
            ),
        )
        report = extension_loader.load({extension_loader.EXTENSION_DIR_VAR: str(self.dir)})
        names = {f.name for f in registry.registered()}
        scenarios = {s.name for s in registry.scenarios()}
        self.assertNotIn("half", names)
        self.assertNotIn("half_scen", scenarios)
        self.assertEqual(report.provenance, {})
        self.assertEqual(len(report.failures), 1)
        self.assertIn("boom", report.failures[0].error)

    def test_collision_with_existing_feature_is_isolated(self):
        from inference_kit import features  # noqa: F401  (registers builtins)

        self.write_extension("clone.py", "python_pipe_size")
        report = extension_loader.load({"IK_EXTENSION_DIR": str(self.dir)})
        self.assertEqual(report.loaded, ())
        self.assertEqual(len(report.failures), 1)
        self.assertIn("already registered", report.failures[0].error)
        self.assertIn("python_pipe_size", registry._REGISTRY)  # builtin intact


class TestLoadDiscipline(ExtensionDirCase):
    def test_load_is_idempotent_within_a_process(self):
        self.write_extension("good.py", "good_feature")
        env = {"IK_EXTENSION_DIR": str(self.dir)}
        first = extension_loader.load(env)
        second = extension_loader.load(env)
        self.assertIs(first, second)
        # A re-import would have raised "already registered" and turned
        # into a failure; the cached report proves it never re-ran.
        self.assertEqual(first.failures, ())

    def test_extension_dir_is_never_added_to_sys_path(self):
        self.write_extension("sglang.py", "shadow_feature")
        sys_path_before = list(sys.path)
        extension_loader.load({"IK_EXTENSION_DIR": str(self.dir)})
        self.assertEqual(sys.path, sys_path_before)
        self.assertNotIn("sglang", sys.modules)
        self.assertIn("shadow_feature", registry._REGISTRY)


class TestCliIntegration(ExtensionDirCase):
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

    def test_dry_run_renders_extension_feature_and_section(self):
        self.write_extension("good.py", "good_feature")
        text, code = self._run(
            ["sglang", "serve", "--model-path", "m"],
            {
                "IK_ALL": "1",
                "IK_DRY_RUN": "1",
                "IK_EXTENSION_DIR": str(self.dir),
            },
        )
        self.assertEqual(code, 0)
        self.assertIn("good_feature (extension: good.py)", text)
        # The annotated name overruns the 26-column field, so level= folds
        # under it at the 6-space injection indent instead of gluing on.
        self.assertIn("(extension: good.py)\n      level=1", text)
        self.assertIn("EXTENSIONS", text)
        # Whitespace-normalized: _wrap folds the EXTENSIONS head onto a
        # continuation line when the temp dir path is long (darwin), so the
        # assertion must not depend on terminal width.
        self.assertIn(f"{self.dir}: 1 loaded (good_feature)", " ".join(text.split()))
        self.assertIn("good_feature_ON=1", text)

    def test_extension_failure_prints_summary_even_when_plan_is_noop(self):
        (self.dir / "broken.py").write_text("this is not python(\n")
        text, _ = self._run(
            ["sglang", "serve"],
            {"IK_EXTENSION_DIR": str(self.dir)},
        )
        self.assertIn("EXTENSIONS", text)
        self.assertIn("failed:", text)
        self.assertIn("broken.py", text)

    def test_unrecognized_command_does_not_load_extensions(self):
        self.write_extension("never.py", "never_seen")
        text, _ = self._run(
            ["./run.sh"],
            {"IK_EXTENSION_DIR": str(self.dir), "IK_ALL": "1"},
        )
        self.assertNotIn("EXTENSIONS", text)
        self.assertNotIn("never_seen", {f.name for f in registry.registered()})

    def test_unset_extension_dir_prints_no_extensions_section(self):
        text, _ = self._run(["sglang", "serve"], {"IK_ALL": "1", "IK_DRY_RUN": "1"})
        self.assertNotIn("EXTENSIONS", text)

    def test_extension_dir_is_documented_in_usage(self):
        self.assertIn("IK_EXTENSION_DIR", cli.USAGE)


class TestSglangPluginIntegration(ExtensionDirCase):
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

    def test_wrapped_launch_imports_and_applies_extension_features(self):
        self.write_extension("demo_apply.py", "demo_apply", text=self.APPLY_PLUGIN)
        err = io.StringIO()
        env = {"IK_ALL": "1", "IK_WRAPPED": "1", "IK_EXTENSION_DIR": str(self.dir)}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            contextlib.redirect_stderr(err),
        ):
            sglang_plugin.register()
        self.assertIn(
            "[inference-kit] demo_apply: applied — demo applied",
            err.getvalue(),
        )

    def test_unwrapped_launch_never_imports_extensions(self):
        self.write_extension("demo_apply.py", "demo_apply", text=self.APPLY_PLUGIN)
        err = io.StringIO()
        env = {"IK_EXTENSION_DIR": str(self.dir)}
        with (
            mock.patch.dict(os.environ, env, clear=True),
            contextlib.redirect_stderr(err),
        ):
            sglang_plugin.register()
        self.assertEqual(err.getvalue(), "")
        self.assertNotIn("demo_apply", {f.name for f in registry.registered()})


if __name__ == "__main__":
    unittest.main()
