import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from inference_kit import cli, config_file, engine_plugins, registry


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
        self.assertEqual(env.get("IK_ENGINE"), "sglang")

    def test_recognized_python_m_form_gets_the_marker(self):
        env = self._exec(["python", "-m", "sglang.launch_server"], {"IK_ALL": "1"})
        self.assertEqual(env.get("IK_WRAPPED"), "1")
        self.assertEqual(env.get("IK_ENGINE"), "sglang")

    def test_unrecognized_command_gets_no_marker(self):
        env = self._exec(["./run.sh"], {"IK_ALL": "1"})
        self.assertNotIn("IK_WRAPPED", env)
        self.assertNotIn("IK_ENGINE", env)

    def test_engine_stamp_overrides_a_user_preset_value(self):
        env = self._exec(["sglang", "serve"], {"IK_ALL": "1", "IK_ENGINE": "vllm"})
        self.assertEqual(env["IK_ENGINE"], "sglang")

    def test_marker_overrides_a_user_preset_value(self):
        env = self._exec(["sglang", "serve"], {"IK_ALL": "1", "IK_WRAPPED": "0"})
        self.assertEqual(env["IK_WRAPPED"], "1")

    def test_marker_is_documented_in_usage(self):
        self.assertIn("IK_WRAPPED", cli.USAGE)
        self.assertIn("IK_ENGINE=", cli.USAGE)

    def test_every_registered_feature_is_documented_in_usage(self):
        from inference_kit import (
            features,  # noqa: F401  (registers on import)
            registry,
        )

        for feature in registry.registered():
            with self.subTest(feature=feature.name):
                self.assertIn(feature.name, cli.USAGE)


class TestConfigFile(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.config_path = os.path.join(self._tmp.name, "inferencekit.toml")

    def _write_config(self, text):
        with open(self.config_path, "w") as fh:
            fh.write(text)

    def _exec(self, extra_env=None):
        env = {"IK_CONFIG_FILE": self.config_path}
        env.update(extra_env or {})
        err = io.StringIO()
        with (
            mock.patch.object(
                sys, "argv", ["inferencekit", "sglang", "serve", "--model-path", "m"]
            ),
            mock.patch.dict(os.environ, env, clear=True),
            contextlib.redirect_stderr(err),
            mock.patch.object(os, "execvpe") as execvpe,
        ):
            cli.main()
        return execvpe.call_args[0][2], err.getvalue()

    def test_file_values_reach_the_exec_env_and_path_is_pinned(self):
        self._write_config('level = 1\n[features.python_pipe_size]\nsize-bytes = "128k"\n')
        env, _ = self._exec()
        self.assertEqual(env.get("IK_ALL"), "1")
        self.assertEqual(env.get("IK_PYTHON_PIPE_SIZE_BYTES"), "128k")
        self.assertEqual(env.get("IK_CONFIG_FILE"), os.path.abspath(self.config_path))

    def test_explicit_env_beats_the_file(self):
        self._write_config("level = 2\n")
        env, _ = self._exec({"IK_ALL": "0"})
        self.assertEqual(env.get("IK_ALL"), "0")

    def test_bad_toml_refuses_to_start(self):
        self._write_config("level = \n")
        with self.assertRaises(SystemExit) as ctx:
            self._exec()
        self.assertEqual(ctx.exception.code, 78)

    def test_missing_explicit_file_refuses_to_start(self):
        # config_path deliberately never written
        with self.assertRaises(SystemExit) as ctx:
            self._exec()
        self.assertEqual(ctx.exception.code, 78)

    def test_unrecognized_command_ignores_a_broken_file(self):
        self._write_config("level = \n")  # would be a hard error if read
        err = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["inferencekit", "./run.sh"]),
            mock.patch.dict(os.environ, {"IK_CONFIG_FILE": self.config_path}, clear=True),
            contextlib.redirect_stderr(err),
            mock.patch.object(os, "execvpe") as execvpe,
        ):
            cli.main()
        execvpe.assert_called_once()
        env = execvpe.call_args[0][2]
        # Rule 2: the broken file is never read, so no error and no
        # [inferencekit] output; the pass-through env stays byte-identical
        # to running without inference-kit, which includes the user-set
        # IK_CONFIG_FILE.
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(env.get("IK_CONFIG_FILE"), self.config_path)

    def test_unknown_feature_key_warns_on_stderr(self):
        self._write_config("[features.python_pipe_size]\nwat = 'x'\n")
        _, err = self._exec()
        self.assertIn("wat", err)

    def test_header_note_names_the_file_as_the_source(self):
        registry.define_scenario("lab", ("python_pipe_size",), level=2)
        self.addCleanup(registry._SCENARIOS.pop, "lab", None)
        self._write_config('scenario = "lab"\nlevel = 1\n')
        _, err = self._exec()
        self.assertIn("scenario: lab\n", err)
        self.assertIn("level:    1, from the config file (overrides the scenario's 2)\n", err)

    def test_config_file_is_documented_in_usage(self):
        self.assertIn(config_file.CONFIG_FILE_VAR, cli.USAGE)


class TestConfigFileSpecGaps(unittest.TestCase):
    """Spec §10 bullets the final review found untested."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.config_path = os.path.join(self._tmp.name, "inferencekit.toml")

    def _write_config(self, text):
        with open(self.config_path, "w") as fh:
            fh.write(text)

    def _exec(self, extra_env=None):
        env = {"IK_CONFIG_FILE": self.config_path}
        env.update(extra_env or {})
        err = io.StringIO()
        with (
            mock.patch.object(
                sys, "argv", ["inferencekit", "sglang", "serve", "--model-path", "m"]
            ),
            mock.patch.dict(os.environ, env, clear=True),
            contextlib.redirect_stderr(err),
            mock.patch.object(os, "execvpe") as execvpe,
        ):
            cli.main()
        return execvpe.call_args[0][2], err.getvalue()

    def test_dry_run_from_the_file_exits_without_exec(self):
        self._write_config("dry-run = true\n")
        err = io.StringIO()
        with (
            mock.patch.object(
                sys, "argv", ["inferencekit", "sglang", "serve", "--model-path", "m"]
            ),
            mock.patch.dict(os.environ, {"IK_CONFIG_FILE": self.config_path}, clear=True),
            contextlib.redirect_stderr(err),
            mock.patch.object(os, "execvpe") as execvpe,
            self.assertRaises(SystemExit) as ctx,
        ):
            cli.main()
        self.assertEqual(ctx.exception.code, 0)
        execvpe.assert_not_called()
        self.assertEqual(execvpe.call_count, 0)
        self.assertIn("IK_DRY_RUN=1, not exec'ing", err.getvalue())

    def test_env_beats_the_file_for_a_feature_param(self):
        self._write_config('[features.python_pipe_size]\nsize-bytes = "128k"\n')
        env, _ = self._exec({"IK_PYTHON_PIPE_SIZE_BYTES": "1m"})
        self.assertEqual(env.get("IK_PYTHON_PIPE_SIZE_BYTES"), "1m")

    def test_pinned_file_beats_a_cwd_decoy_in_process(self):
        self._write_config("level = 1\n")
        decoy = tempfile.TemporaryDirectory()
        self.addCleanup(decoy.cleanup)
        with open(os.path.join(decoy.name, "inferencekit.toml"), "w") as fh:
            fh.write("level = 3\n")
        # merged() discovers from the process cwd by default (it takes no
        # start_dir), so the decoy is genuinely discoverable.
        original_cwd = os.getcwd()
        os.chdir(decoy.name)
        self.addCleanup(os.chdir, original_cwd)
        config_file._reset()
        self.addCleanup(config_file._reset)
        merged = config_file.merged({"IK_CONFIG_FILE": self.config_path})
        self.assertEqual(merged.get("IK_ALL"), "1")

    def test_file_only_emits_declared_ik_vars(self):
        self._write_config('wat = "x"\n')
        base_env, _ = self._exec()
        self._write_config('wat = "x"\n[features.python_pipe_size]\nsize-bytes = "128k"\n')
        file_env, _ = self._exec()
        self.assertEqual(file_env.get("IK_PYTHON_PIPE_SIZE_BYTES"), "128k")
        self.assertEqual(set(file_env) - set(base_env), {"IK_PYTHON_PIPE_SIZE_BYTES"})

    def test_file_value_parses_like_a_hand_written_env_var(self):
        # Parity: the launcher hands file values to features exactly as the
        # env path would — no extra validation, no sanitization. A bogus
        # size degrades inside the feature (default fallback) either way.
        self._write_config('[features.python_pipe_size]\nsize-bytes = "bogus"\n')
        env, _ = self._exec()
        self.assertEqual(env.get("IK_PYTHON_PIPE_SIZE_BYTES"), "bogus")

    def test_file_sourced_strict_error_refuses_like_the_env_var(self):
        # Parity: a bad feature value from the file refuses with 78 exactly
        # like the same value hand-set as an env var.
        from inference_kit import registry

        def plan(ctx):
            if ctx.env.get("IK_PROBE_MODE") == "bogus":
                raise registry.ConfigError("probe: bogus mode")
            return registry.Injection()

        registry.register(
            "probe",
            level=1,
            engines=("sglang",),
            plan=plan,
            params={"mode": "IK_PROBE_MODE"},
        )
        self.addCleanup(registry._REGISTRY.pop, "probe", None)

        for sourced in ("file", "env"):
            with self.subTest(sourced=sourced):
                self._write_config('[features.probe]\nenabled = true\nmode = "bogus"\n')
                extra = None if sourced == "file" else {"IK_PROBE_MODE": "bogus"}
                with self.assertRaises(SystemExit) as ctx:
                    self._exec(extra)
                self.assertEqual(ctx.exception.code, 78)


class TestPluginEnumerationFailure(unittest.TestCase):
    """A broken importlib.metadata scan (say an unreadable dist-info) must
    cost the gating at most, never the launch — rule 2: inferenceKit stays an
    optional layer, not a required step that can fail startup."""

    def _exec(self, argv, env=None):
        err = io.StringIO()
        with mock.patch.object(sys, "argv", ["inferencekit"] + argv):
            with mock.patch.dict(os.environ, env or {}, clear=True):
                with contextlib.redirect_stderr(err):
                    with mock.patch.object(os, "execvpe") as execvpe:
                        cli.main()
        return execvpe.call_args, err.getvalue()

    def test_zero_config_launch_survives_a_broken_metadata_scan(self):
        # The scan runs on every recognized command, so this failure vector
        # needs no explicit IK_* gesture — an IK_ALL=0 wrap walks into it.
        with mock.patch(
            "importlib.metadata.entry_points",
            side_effect=OSError("metadata unreadable"),
        ):
            call, err = self._exec(["sglang", "serve", "--model-path", "m"])

        program, argv, env = call[0][0], call[0][1], call[0][2]
        self.assertEqual(program, "sglang")
        self.assertEqual(argv, ["sglang", "serve", "--model-path", "m"])
        self.assertEqual(env["IK_WRAPPED"], "1")
        self.assertNotIn("SGLANG_PLUGINS", env)
        self.assertIn("engine-plugin enumeration failed", err)

    def test_a_requested_block_degrades_to_a_warning_not_a_crash(self):
        with mock.patch(
            "importlib.metadata.entry_points",
            side_effect=OSError("metadata unreadable"),
        ):
            call, err = self._exec(
                ["sglang", "serve"],
                {"IK_ENGINE_PLUGINS_BLOCK": "hook_a"},
            )
        self.assertNotIn("SGLANG_PLUGINS", call[0][2])
        self.assertIn("engine-plugin enumeration failed", err)
        self.assertIn("hook_a", err)  # the un-honored request is still named


class TestCrashingFeaturePlan(unittest.TestCase):
    """A feature whose plan() crashes — an IK_EXTENSION_DIR extension module
    registers through the same registry.register and runs through the same
    seam — must cost the plugin, never the launch (rule 2)."""

    def test_launch_survives_and_the_summary_names_the_plugin(self):
        from inference_kit import registry

        def crash(_ctx):
            raise RuntimeError("plugin bug")

        registry.register("crashy_plugin", level=1, engines=("sglang",), plan=crash)
        self.addCleanup(registry._REGISTRY.pop, "crashy_plugin", None)

        err = io.StringIO()
        with mock.patch.object(
            sys, "argv", ["inferencekit", "sglang", "serve", "--model-path", "m"]
        ):
            with mock.patch.dict(os.environ, {"IK_CRASHY_PLUGIN": "1"}, clear=True):
                with contextlib.redirect_stderr(err):
                    with mock.patch.object(os, "execvpe") as execvpe:
                        cli.main()

        program, argv, env = execvpe.call_args[0]
        self.assertEqual(program, "sglang")
        self.assertEqual(argv, ["sglang", "serve", "--model-path", "m"])
        self.assertEqual(env["IK_WRAPPED"], "1")
        self.assertIn("crashy_plugin: plan() raised RuntimeError: plugin bug", err.getvalue())


class TestScenarioSurface(unittest.TestCase):
    def setUp(self):
        from inference_kit import registry

        registry.define_scenario("lab", ("python_pipe_size",), level=1)
        self.addCleanup(registry._SCENARIOS.pop, "lab", None)

    def _run(self, argv, env=None):
        err = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["inferencekit"] + argv),
            mock.patch.dict(os.environ, env or {}, clear=True),
            contextlib.redirect_stderr(err),
            mock.patch.object(os, "execvpe"),
        ):
            try:
                cli.main()
            except SystemExit:
                pass
        return err.getvalue()

    def test_scenario_is_documented_in_usage(self):
        self.assertIn("IK_SCENARIO", cli.USAGE)

    def test_active_scenario_renders_in_the_summary_header(self):
        text = self._run(["sglang", "serve"], {"IK_DRY_RUN": "1", "IK_SCENARIO": "lab"})
        self.assertIn("\nscenario: lab\n", text)
        # SKIPPED carries the reason; enabled attribution rides the header.
        self.assertIn("not named by scenario: lab", text)
        # The dial defaults to the scenario's verified level (1), not IK_ALL=0.
        self.assertIn(
            "engine:   sglang\nscenario: lab\n"
            "level:    1, from the scenario (IK_ALL was not set)\n" + "-" * 78,
            text,
        )

    def test_inactive_scenario_renders_no_header_line(self):
        text = self._run(["sglang", "serve"], {"IK_DRY_RUN": "1"})
        self.assertNotIn("\nscenario:", text)

    def test_unknown_scenario_warns_in_the_summary(self):
        text = self._run(["sglang", "serve"], {"IK_DRY_RUN": "1", "IK_SCENARIO": "nope"})
        self.assertIn("unknown scenario 'nope'", text)

    def test_broken_scenario_refuses_to_start(self):
        # Static integrity is a transaction: a scenario naming an
        # unregistered member makes the launcher refuse (EX_CONFIG) instead
        # of starting with a silently shortened pool.
        from inference_kit import registry

        registry.define_scenario("broken_lab", ("python_pipe_size", "ghost"), level=1)
        self.addCleanup(registry._SCENARIOS.pop, "broken_lab", None)
        err = io.StringIO()
        code = None
        with (
            mock.patch.object(sys, "argv", ["inferencekit", "sglang", "serve"]),
            mock.patch.dict(os.environ, {"IK_SCENARIO": "broken_lab"}, clear=True),
            contextlib.redirect_stderr(err),
            mock.patch.object(os, "execvpe"),
        ):
            try:
                cli.main()
            except SystemExit as exc:
                code = exc.code
        self.assertEqual(code, 78)
        self.assertIn("refusing to start", err.getvalue())
        self.assertIn("ghost", err.getvalue())

    def test_resolved_but_inert_scenario_still_prints_the_summary(self):
        from inference_kit import registry

        registry.define_scenario("quiet_lab", (), level=1)
        self.addCleanup(registry._SCENARIOS.pop, "quiet_lab", None)
        # The venv's own entry point makes the engine-plugin observation
        # non-quiet; suppress it so the summary's only trigger is the scenario.
        with mock.patch.object(engine_plugins, "_entry_points", return_value=[]):
            text = self._run(["sglang", "serve"], {"IK_SCENARIO": "quiet_lab"})
        self.assertIn("\nscenario: quiet_lab\n", text)


class TestExtensionRename(unittest.TestCase):
    def test_usage_documents_the_new_var_and_section(self):
        self.assertIn("IK_EXTENSION_DIR", cli.USAGE)
        self.assertNotIn("IK_FEATURE_DIR", cli.USAGE)

    def test_reserved_name_follows_the_rename(self):
        from inference_kit import registry

        self.assertIn("extension_dir", registry._RESERVED_NAMES)
        self.assertNotIn("feature_dir", registry._RESERVED_NAMES)

    def test_config_file_key_is_extension_dir(self):
        self.assertIn("extension-dir", config_file._FRAMEWORK_KEYS)
        self.assertNotIn("feature-dir", config_file._FRAMEWORK_KEYS)


class TestSummaryHeader(unittest.TestCase):
    def _render(self, **kwargs):
        base = {"engine": "sglang", "level": 0}
        base.update(kwargs)
        return cli.render_summary(registry.Plan(**base))

    def test_engine_line_is_aligned_key_value(self):
        self.assertIn("\nengine:   sglang\n", self._render())

    def test_scenario_line_is_standalone(self):
        self.assertIn("\nscenario: prod\n", self._render(scenario="prod"))

    def test_level_note_scenario_default(self):
        self.assertIn(
            "\nlevel:    2, from the scenario (IK_ALL was not set)\n",
            self._render(level=2, scenario="prod", level_source="scenario", scenario_dial=2),
        )

    def test_level_note_ik_all_overrides(self):
        self.assertIn(
            "\nlevel:    3, from IK_ALL (overrides the scenario's 1)\n",
            self._render(level=3, scenario="prod", level_source="ik_all", scenario_dial=1),
        )

    def test_level_note_from_file(self):
        self.assertIn(
            "\nlevel:    1, from the config file\n",
            self._render(level=1, level_source="file"),
        )

    def test_level_note_file_overriding_scenario(self):
        self.assertIn(
            "\nlevel:    1, from the config file (overrides the scenario's 2)\n",
            self._render(level=1, scenario="prod", level_source="file", scenario_dial=2),
        )

    def test_pure_default_has_no_level_line(self):
        self.assertNotIn("\nlevel:", self._render())

    def test_plain_ik_all_without_scenario(self):
        self.assertIn("\nlevel:    2, from IK_ALL\n", self._render(level=2, level_source="ik_all"))


class TestSummaryBody(unittest.TestCase):
    @staticmethod
    def _feature(name, level=1):
        return registry.Feature(
            name=name,
            level=level,
            engines=frozenset({"sglang"}),
            plan=lambda ctx: registry.Injection(),
        )

    @staticmethod
    def _decision(feature, enabled=True, reason="level 1 <= IK_ALL=1", injection=None):
        return registry.Decision(feature, enabled, reason, injection)

    def test_sections_carry_counts(self):
        plan = registry.Plan(
            engine="sglang",
            level=1,
            decisions=(self._decision(self._feature("a")),),
        )
        text = cli.render_summary(plan)
        self.assertIn("\nENABLED (1)\n", text)
        self.assertIn("\nSKIPPED (0)\n", text)

    def test_long_name_folds_instead_of_gluing(self):
        name = "a_really_long_extension_feature_name"
        decision = self._decision(self._feature(name))
        text = cli.render_summary(registry.Plan(engine="sglang", level=1, decisions=(decision,)))
        self.assertIn(f"\n  {name}\n", text)  # whole first line, no padding glue
        self.assertIn("level=1", text)
        for line in text.splitlines():
            self.assertLessEqual(len(line), 78)

    def test_extension_annotation_folds(self):
        from inference_kit import extension_loader

        decision = registry.Decision(
            self._feature("mx"),
            True,
            "level 1 <= IK_ALL=1",
            registry.Injection(note="applied in-process"),
        )
        report = extension_loader.ExtensionReport(
            dirs=("/d",),
            loaded=(extension_loader.LoadedExtension(path="/d/mx.py", features=("mx",)),),
            failures=(),
        )
        text = cli.render_summary(
            registry.Plan(engine="sglang", level=1, decisions=(decision,)),
            extension_report=report,
        )
        self.assertIn("(extension: mx.py)", text)
        for line in text.splitlines():
            self.assertLessEqual(len(line), 78)

    def test_warnings_are_wrapped_to_width(self):
        plan = registry.Plan(engine="sglang", level=1, warnings=("w" * 200 + " tail",))
        for line in cli.render_summary(plan).splitlines():
            self.assertLessEqual(len(line), 78)

    def test_injection_lines_use_the_six_space_indent(self):
        decision = registry.Decision(
            self._feature("a"),
            True,
            "level 1 <= IK_ALL=1",
            registry.Injection(env={"IK_X": "1"}, argv=("--flag", "v")),
        )
        text = cli.render_summary(registry.Plan(engine="sglang", level=1, decisions=(decision,)))
        self.assertIn("\n      + argv: --flag v\n", text)
        self.assertIn("\n      + env:  IK_X=1\n", text)


class TestMainModule(unittest.TestCase):
    def test_python_dash_m_invokes_the_cli(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        env = {**os.environ, "PYTHONPATH": repo_root}
        proc = subprocess.run(
            [sys.executable, "-m", "inference_kit"],
            check=False,
            capture_output=True,
            text=True,
            env=env,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("usage", proc.stderr.lower())


if __name__ == "__main__":
    unittest.main()
