"""Tests for inference_kit.config_file — discovery, parsing, validation."""

import contextlib
import io
import os
import tempfile
import unittest
from unittest import mock

from inference_kit import config_file, registry, runtime


class _Sandbox(unittest.TestCase):
    """A throwaway directory tree for discovery tests."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    def _write(self, *parts, text=""):
        path = os.path.join(self.root, *parts)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)
        return path

    def _read(self, env=None, **kwargs):
        kwargs.setdefault("start_dir", self.root)
        return config_file.read(env or {}, **kwargs)


class TestDiscovery(_Sandbox):
    def test_explicit_path_is_used_and_made_absolute(self):
        path = self._write("ik.toml", text="level = 1\n")
        env = {config_file.CONFIG_FILE_VAR: path}
        # start_dir deliberately has its own (wrong) file: explicit wins
        self._write("inferencekit.toml", text="level = 2\n")
        config = self._read(env)
        self.assertEqual(config.path, os.path.abspath(path))
        self.assertEqual(config.framework["level"], 1)

    def test_explicit_missing_file_raises(self):
        env = {config_file.CONFIG_FILE_VAR: os.path.join(self.root, "nope.toml")}
        with self.assertRaises(config_file.ConfigFileError):
            self._read(env)

    def test_explicit_missing_file_quiet_returns_empty(self):
        env = {config_file.CONFIG_FILE_VAR: os.path.join(self.root, "nope.toml")}
        config = self._read(env, quiet=True)
        self.assertIsNone(config.path)

    def test_standalone_file_found_in_start_dir(self):
        self._write("sub/inferencekit.toml", text="level = 1\n")
        config = self._read(start_dir=os.path.join(self.root, "sub"))
        self.assertEqual(config.path, os.path.join(self.root, "sub", "inferencekit.toml"))

    def test_dotted_variant_found(self):
        self._write(".inferencekit.toml", text="level = 1\n")
        self.assertEqual(self._read().path, os.path.join(self.root, ".inferencekit.toml"))

    def test_walk_up_finds_file_in_parent(self):
        self._write("inferencekit.toml", text="level = 1\n")
        self._write("sub/deeper/.keep", text="")
        config = self._read(start_dir=os.path.join(self.root, "sub", "deeper"))
        self.assertEqual(config.path, os.path.join(self.root, "inferencekit.toml"))

    def test_pyproject_without_section_is_skipped(self):
        self._write("sub/pyproject.toml", text="[project]\nname = 'x'\n")
        self._write("pyproject.toml", text="[tool.inferencekit]\nlevel = 1\n")
        config = self._read(start_dir=os.path.join(self.root, "sub"))
        self.assertEqual(config.path, os.path.join(self.root, "pyproject.toml"))

    def test_pyproject_with_scalar_tool_is_skipped(self):
        # tool = "x" is valid TOML but not a table — must not crash discovery
        self._write("sub/pyproject.toml", text='tool = "x"\n')
        self._write("pyproject.toml", text="[tool.inferencekit]\nlevel = 1\n")
        config = self._read(start_dir=os.path.join(self.root, "sub"))
        self.assertEqual(config.path, os.path.join(self.root, "pyproject.toml"))

    def test_pyproject_with_section_found(self):
        self._write("pyproject.toml", text="[tool.inferencekit]\nlevel = 1\n")
        config = self._read()
        self.assertEqual(config.framework, {"level": 1})

    def test_standalone_beats_pyproject_in_same_dir(self):
        self._write("pyproject.toml", text="[tool.inferencekit]\nlevel = 1\n")
        self._write("inferencekit.toml", text="level = 2\n")
        config = self._read()
        self.assertEqual(config.framework["level"], 2)

    def test_no_file_anywhere_returns_none_path(self):
        self.assertIsNone(self._read().path)

    def test_no_parser_warns_once_and_returns_empty(self):
        self._write("inferencekit.toml", text="level = 1\n")
        err = io.StringIO()
        with (
            mock.patch.object(config_file, "_toml", None),
            contextlib.redirect_stderr(err),
        ):
            config = self._read()
        self.assertIsNone(config.path)
        self.assertIn("tomli", err.getvalue())

    def test_no_parser_quiet_is_silent(self):
        self._write("inferencekit.toml", text="level = 1\n")
        err = io.StringIO()
        with (
            mock.patch.object(config_file, "_toml", None),
            contextlib.redirect_stderr(err),
        ):
            config = self._read(quiet=True)
        self.assertIsNone(config.path)
        self.assertEqual(err.getvalue(), "")


class TestParsing(_Sandbox):
    def test_bad_toml_raises_with_path(self):
        path = self._write("inferencekit.toml", text="level = \n")
        with self.assertRaises(config_file.ConfigFileError) as ctx:
            self._read()
        self.assertIn(path, str(ctx.exception))

    def test_bad_toml_quiet_returns_empty(self):
        self._write("inferencekit.toml", text="level = \n")
        self.assertIsNone(self._read(quiet=True).path)

    def test_explicit_pyproject_without_section_raises(self):
        path = self._write("pyproject.toml", text="[project]\nname = 'x'\n")
        env = {config_file.CONFIG_FILE_VAR: path}
        with self.assertRaises(config_file.ConfigFileError):
            self._read(env)

    def test_explicit_pyproject_scalar_tool_raises(self):
        path = self._write("pyproject.toml", text='tool = "x"\n')
        env = {config_file.CONFIG_FILE_VAR: path}
        with self.assertRaises(config_file.ConfigFileError):
            self._read(env)

    def test_explicit_pyproject_scalar_tool_quiet_returns_empty(self):
        path = self._write("pyproject.toml", text="tool = [1, 2]\n")
        env = {config_file.CONFIG_FILE_VAR: path}
        self.assertIsNone(self._read(env, quiet=True).path)

    @unittest.skipIf(
        hasattr(os, "geteuid") and os.geteuid() == 0,
        "chmod 000 is not enforced when running as root",
    )
    def test_unreadable_file_raises(self):
        path = self._write("inferencekit.toml", text="level = 1\n")
        os.chmod(path, 0o000)
        self.addCleanup(os.chmod, path, 0o644)
        with self.assertRaises(config_file.ConfigFileError):
            self._read()

    @unittest.skipIf(
        hasattr(os, "geteuid") and os.geteuid() == 0,
        "chmod 000 is not enforced when running as root",
    )
    def test_unreadable_file_quiet_returns_empty(self):
        path = self._write("inferencekit.toml", text="level = 1\n")
        os.chmod(path, 0o000)
        self.addCleanup(os.chmod, path, 0o644)
        self.assertIsNone(self._read(quiet=True).path)

    def test_open_oserror_raises_and_quiet_returns_empty(self):
        # Deterministic OSError coverage for platforms where chmod 000 is
        # not honored (e.g. running as root).
        path = os.path.join(self.root, "inferencekit.toml")
        env = {config_file.CONFIG_FILE_VAR: path}
        real_open = open

        def denial(name, *args, **kwargs):
            if name == path:
                raise PermissionError(13, "Permission denied", name)
            return real_open(name, *args, **kwargs)

        with mock.patch("builtins.open", side_effect=denial):
            with self.assertRaises(config_file.ConfigFileError):
                self._read(env)
            self.assertIsNone(self._read(env, quiet=True).path)

    def test_features_table_is_split_out(self):
        self._write(
            "inferencekit.toml",
            text=("level = 1\n[features.python_pipe_size]\nenabled = true\n"),
        )
        config = self._read()
        self.assertEqual(config.framework, {"level": 1})
        self.assertEqual(config.features, {"python_pipe_size": {"enabled": True}})

    def test_unknown_top_level_key_warns(self):
        self._write("inferencekit.toml", text="wat = 1\n")
        config = self._read()
        self.assertTrue(any("wat" in w for w in config.warnings))

    def test_non_table_features_raises(self):
        self._write("inferencekit.toml", text="features = 3\n")
        with self.assertRaises(config_file.ConfigFileError):
            self._read()


class TestStructuralValidation(_Sandbox):
    def _file(self, body):
        self._write("inferencekit.toml", text=body)
        return self._read()

    def test_level_must_be_int(self):
        for bad in ("level = true\n", "level = '1'\n", "level = 1.5\n"):
            with self.assertRaises(config_file.ConfigFileError):
                self._file(bad)

    def test_dry_run_must_be_bool(self):
        with self.assertRaises(config_file.ConfigFileError):
            self._file("dry-run = 1\n")

    def test_extension_dir_accepts_string_and_list(self):
        config = self._file('extension-dir = "/a"\n')
        self.assertEqual(config.framework["extension-dir"], "/a")
        config = self._file('extension-dir = ["/a", "/b"]\n')
        self.assertEqual(config.framework["extension-dir"], ["/a", "/b"])

    def test_extension_dir_rejects_int(self):
        with self.assertRaises(config_file.ConfigFileError):
            self._file("extension-dir = 3\n")

    def test_scenario_must_be_a_non_empty_string(self):
        for bad in ("scenario = 1\n", "scenario = true\n", 'scenario = ""\n'):
            with self.assertRaises(config_file.ConfigFileError):
                self._file(bad)

    def test_feature_value_must_be_str_int_or_bool(self):
        with self.assertRaises(config_file.ConfigFileError):
            self._file("[features.x]\nurl = 1.5\n")

    def test_nested_table_in_feature_section_raises(self):
        with self.assertRaises(config_file.ConfigFileError):
            self._file("[features.x.sub]\nurl = 'y'\n")

    def test_enabled_must_be_bool(self):
        with self.assertRaises(config_file.ConfigFileError):
            self._file("[features.x]\nenabled = 'yes'\n")


class TestFrameworkValues(unittest.TestCase):
    def _values(self, body):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "inferencekit.toml")
            with open(path, "w") as fh:
                fh.write(body)
            config = config_file.read({}, start_dir=tmp)
            return config_file.framework_values(config)

    def test_level_dry_run_and_extension_dir(self):
        values = self._values('level = 2\ndry-run = true\nextension-dir = "/opt/ik"\n')
        self.assertEqual(
            values,
            {
                "IK_ALL": "2",
                "IK_DRY_RUN": "1",
                "IK_EXTENSION_DIR": "/opt/ik",
            },
        )

    def test_scenario_maps_to_env(self):
        self.assertEqual(self._values('scenario = "prod"\n'), {"IK_SCENARIO": "prod"})

    def test_dry_run_false_maps_to_zero(self):
        self.assertEqual(self._values("dry-run = false\n"), {"IK_DRY_RUN": "0"})

    def test_extension_dir_list_joins_with_pathsep(self):
        values = self._values('extension-dir = ["/a", "/b"]\n')
        self.assertEqual(values["IK_EXTENSION_DIR"], "/a" + os.pathsep + "/b")

    def test_empty_config_maps_to_nothing(self):
        self.assertEqual(config_file.framework_values(config_file.FileConfig(None)), {})


class TestFeatureValues(unittest.TestCase):
    def _config(self, body):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "inferencekit.toml")
            with open(path, "w") as fh:
                fh.write(body)
            return config_file.read({}, start_dir=tmp)

    def test_builtin_params_are_mapped(self):
        from inference_kit import features  # noqa: F401  (registers on import)

        config = self._config('[features.python_pipe_size]\nenabled = true\nsize-bytes = "128k"\n')
        values, warnings = config_file.feature_values(config)
        self.assertEqual(
            values,
            {
                "IK_PYTHON_PIPE_SIZE": "1",
                "IK_PYTHON_PIPE_SIZE_BYTES": "128k",
            },
        )
        self.assertEqual(warnings, ())

    def test_bool_and_int_stringify(self):
        from inference_kit import features  # noqa: F401

        config = self._config("[features.python_pipe_size]\nsize-bytes = 131072\n")
        values, _ = config_file.feature_values(config)
        self.assertEqual(values["IK_PYTHON_PIPE_SIZE_BYTES"], "131072")

    def test_enabled_false_maps_to_zero(self):
        from inference_kit import features  # noqa: F401

        config = self._config("[features.python_pipe_size]\nenabled = false\n")
        values, _ = config_file.feature_values(config)
        self.assertEqual(values["IK_PYTHON_PIPE_SIZE"], "0")

    def test_unknown_feature_section_warns(self):
        config = self._config("[features.nope]\nenabled = true\n")
        values, warnings = config_file.feature_values(config)
        self.assertEqual(values, {})
        self.assertTrue(any("nope" in w for w in warnings))

    def test_unknown_key_in_known_feature_warns(self):
        from inference_kit import features  # noqa: F401

        config = self._config("[features.python_pipe_size]\nwat = 'x'\n")
        values, warnings = config_file.feature_values(config)
        self.assertEqual(values, {})
        self.assertTrue(any("wat" in w for w in warnings))


class TestMerged(unittest.TestCase):
    def setUp(self):
        config_file._reset()
        self.addCleanup(config_file._reset)

    def test_file_values_merge_under_real_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "inferencekit.toml")
            with open(path, "w") as fh:
                fh.write("level = 1\n")
            env = {"IK_CONFIG_FILE": path, "IK_DRY_RUN": "0"}
            merged = config_file.merged(env)
        self.assertEqual(merged["IK_ALL"], "1")
        self.assertEqual(merged["IK_DRY_RUN"], "0")  # env wins
        self.assertEqual(merged["IK_CONFIG_FILE"], path)

    def test_hard_error_degrades_to_pure_env_when_not_quiet(self):
        env = {"IK_CONFIG_FILE": "/nonexistent/x.toml"}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            merged = config_file.merged(env)
        self.assertEqual(merged, dict(env))
        self.assertIn("ignoring config file", err.getvalue())  # loud, but the engine lives

    def test_hard_error_is_silent_when_quiet(self):
        env = {"IK_CONFIG_FILE": "/nonexistent/x.toml"}
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            merged = config_file.merged(env, quiet=True)
        self.assertEqual(merged, dict(env))
        self.assertEqual(err.getvalue(), "")

    def test_result_is_cached_per_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "inferencekit.toml")
            with open(path, "w") as fh:
                fh.write("level = 1\n")
            first = config_file.merged({"IK_CONFIG_FILE": path})
        second = config_file.merged({})  # different env, same process
        self.assertEqual(first, second)

    def test_scenario_from_file_reaches_runtime_apply_all(self):
        # The fused end-to-end: file → IK_SCENARIO → resolve_scenario inside
        # runtime.apply_all (env=None path). The scenario names
        # access_log_filter, a plan-only feature, so the in-process loop stays
        # inert and the assertion is about resolution, not patching.
        saved = dict(registry._SCENARIOS)
        self.addCleanup(lambda: (registry._SCENARIOS.clear(), registry._SCENARIOS.update(saved)))
        registry.define_scenario("lab", ("access_log_filter",), level=1)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "inferencekit.toml")
            with open(path, "w") as fh:
                fh.write('scenario = "lab"\n')
            with mock.patch.dict(
                os.environ, {"IK_CONFIG_FILE": path, "IK_WRAPPED": "1"}, clear=True
            ):
                report = runtime.apply_all("sglang")
        self.assertEqual(report.scenario, "lab")
        self.assertEqual(report.scenario_warnings, ())


if __name__ == "__main__":
    unittest.main()
