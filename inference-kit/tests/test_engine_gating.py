import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from inference_kit import cli, engine_plugins, registry
from inference_kit.registry import Plan


def report(**kwargs):
    return engine_plugins.GateReport(**kwargs)


def render(rep=None, plan=None):
    return cli.render_summary(plan or Plan(engine="sglang", level=0), report=rep)


class TestEnginePluginsSection(unittest.TestCase):
    def test_subsection_headings_render(self):
        entries = (engine_plugins.PluginEntry("hook_a", "sglang.srt.plugins", "pkg-a", True),)
        text = render(report(entries=entries, inject={"SGLANG_PLUGINS": "inference_kit"}))
        self.assertIn("observed only; never loaded by inference-kit", text)
        self.assertIn("  installed:", text)
        self.assertIn("  injected allowlist:", text)
        self.assertIn("SGLANG_PLUGINS=inference_kit", text)

    def test_unreachable_renders_its_own_subsection(self):
        blocked = (engine_plugins.BlockRequest("npu", "IK_ENGINE_PLUGINS_BLOCK (user)"),)
        unreachable = (
            (
                engine_plugins.BlockRequest("npu", "IK_ENGINE_PLUGINS_BLOCK (user)"),
                (
                    "also selected via SGLANG_PLATFORM; the allowlist cannot "
                    "reach an explicitly selected platform"
                ),
            ),
        )
        text = render(report(blocked=blocked, unreachable=unreachable))
        self.assertIn("  blocked but unreachable:", text)
        self.assertIn("SGLANG_PLATFORM", text)
        self.assertIn("npu", text)

    def test_section_lists_installed_plugins_with_group_and_dist(self):
        entries = (
            engine_plugins.PluginEntry("hook_a", "sglang.srt.plugins", "pkg-a", True),
            engine_plugins.PluginEntry("npu", "sglang.srt.platforms", "pkg-npu", True),
        )
        text = render(report(entries=entries))
        self.assertIn("ENGINE PLUGINS", text)
        self.assertIn("  installed:", text)
        self.assertIn("hook_a", text)
        self.assertIn("sglang.srt.plugins", text)
        self.assertIn("pkg-a", text)

    def test_unblockable_entries_are_marked_and_never_blocked(self):
        entries = (engine_plugins.PluginEntry("logits_p", "vllm.logits_processors", "", False),)
        blocked = (engine_plugins.BlockRequest("logits_p", "x"),)
        text = render(report(entries=entries, blocked=blocked))
        self.assertIn("[not blockable]", text)

    def test_blocked_requests_carry_attribution(self):
        entries = (engine_plugins.PluginEntry("hook_a", "sglang.srt.plugins", "", True),)
        blocked = (
            engine_plugins.BlockRequest("hook_a", "IK_ENGINE_PLUGINS_BLOCK (user)"),
            engine_plugins.BlockRequest("hook_b", "feature: python_pipe_size"),
        )
        text = render(report(entries=entries, blocked=blocked))
        self.assertIn("by IK_ENGINE_PLUGINS_BLOCK (user)", text)
        self.assertIn("by feature: python_pipe_size", text)

    def test_injected_allowlist_is_shown_in_the_section(self):
        entries = (engine_plugins.PluginEntry("hook_a", "sglang.srt.plugins", "", True),)
        text = render(report(entries=entries, inject={"SGLANG_PLUGINS": "inference_kit"}))
        self.assertIn("injected allowlist:", text)
        self.assertIn("SGLANG_PLUGINS=inference_kit", text)

    def test_warnings_render_inside_the_section(self):
        text = render(report(warnings=("something the operator must see",)))
        self.assertIn("ENGINE PLUGINS", text)
        self.assertIn("something the operator must see", text)

    def test_quiet_report_renders_no_section(self):
        text = render(report())
        self.assertNotIn("ENGINE PLUGINS", text)

    def test_no_report_renders_no_section(self):
        self.assertNotIn("ENGINE PLUGINS", render(None))

    def test_render_summary_still_accepts_a_lone_plan(self):
        # The pre-existing call shape (tests/test_registry.py) must keep working.
        self.assertIn("ENABLED", cli.render_summary(Plan(engine="sglang", level=0)))


class TestUsage(unittest.TestCase):
    def test_block_var_is_documented(self):
        self.assertIn("IK_ENGINE_PLUGINS_BLOCK", cli.USAGE)
        self.assertIn("SGLANG_PLUGINS", cli.USAGE)
        self.assertIn("VLLM_PLUGINS", cli.USAGE)


SGLANG_WORLD = {
    "sglang.srt.plugins": [
        engine_plugins.PluginEntry("hook_a", "sglang.srt.plugins", "pkg-a", True),
        engine_plugins.PluginEntry("hook_b", "sglang.srt.plugins", "pkg-b", True),
    ],
    "sglang.srt.platforms": [
        engine_plugins.PluginEntry("npu", "sglang.srt.platforms", "pkg-npu", True)
    ],
}


class CliCase(unittest.TestCase):
    """Run the real launcher against a faked installed-plugin world."""

    def setUp(self):
        # Tests that register throwaway features must not pollute the
        # module-level registry other tests rely on.
        self._saved = dict(registry._REGISTRY)
        self.addCleanup(self._restore_registry)

    def _restore_registry(self):
        registry._REGISTRY.clear()
        registry._REGISTRY.update(self._saved)

    def _world_patches(self, world):
        if world is None:
            return []
        return [
            mock.patch.object(
                engine_plugins,
                "_entry_points",
                side_effect=lambda g: self._fake_eps(world, g),
            )
        ]

    @staticmethod
    def _fake_eps(world, group):
        # enumerate_plugins reads .name / .dist; build minimal stand-ins.
        eps = []
        for entry in world.get(group, ()):
            eps.append(
                SimpleNamespace(
                    name=entry.name,
                    value="m:a",
                    group=group,
                    dist=SimpleNamespace(name=entry.dist) if entry.dist else None,
                )
            )
        return eps

    def _run(self, argv, env, world=None):
        """Full launcher run. Returns (stderr, exit_code_or_None, exec_env)."""
        err = io.StringIO()
        code = None
        exec_env = None
        with (
            mock.patch.object(sys, "argv", ["inferencekit"] + argv),
            mock.patch.dict(os.environ, env, clear=True),
            contextlib.redirect_stderr(err),
            contextlib.ExitStack() as stack,
        ):
            for patch in self._world_patches(world):
                stack.enter_context(patch)
            execvpe = stack.enter_context(mock.patch.object(os, "execvpe"))
            try:
                cli.main()
            except SystemExit as exc:
                code = exc.code
        if execvpe.call_args:
            exec_env = execvpe.call_args[0][2]
        return err.getvalue(), code, exec_env


class TestObservation(CliCase):
    def test_installed_plugins_are_observed_in_the_summary(self):
        text, _, _ = self._run(["sglang", "serve"], {"IK_DRY_RUN": "1"}, world=SGLANG_WORLD)
        self.assertIn("ENGINE PLUGINS", text)
        self.assertIn("hook_a", text)
        self.assertIn("pkg-a", text)

    def test_no_plugins_no_section(self):
        text, _, _ = self._run(["sglang", "serve"], {"IK_DRY_RUN": "1"}, world={})
        self.assertNotIn("ENGINE PLUGINS", text)

    def test_unrecognized_command_skips_the_mechanism_entirely(self):
        text, _, exec_env = self._run(
            ["./run.sh"],
            {"IK_ENGINE_PLUGINS_BLOCK": "hook_a"},
            world=SGLANG_WORLD,
        )
        self.assertNotIn("ENGINE PLUGINS", text)
        self.assertNotIn("SGLANG_PLUGINS", exec_env)


class TestZeroInjection(CliCase):
    def test_no_request_leaves_exec_env_untouched(self):
        # Acceptance #3: with nothing requested, no allowlist key is injected —
        # byte-identical to the bare wrapper (stderr may still show the
        # observation section; that is the point of observing).
        _, _, exec_env = self._run(["sglang", "serve"], {}, world=SGLANG_WORLD)
        self.assertNotIn("SGLANG_PLUGINS", exec_env)
        self.assertEqual(exec_env.get("IK_WRAPPED"), "1")


class TestBlocking(CliCase):
    def test_user_block_injects_the_computed_allowlist(self):
        text, _, exec_env = self._run(
            ["sglang", "serve"],
            {"IK_ENGINE_PLUGINS_BLOCK": "hook_a"},
            world=SGLANG_WORLD,
        )
        self.assertEqual(exec_env["SGLANG_PLUGINS"], "hook_b,inference_kit,npu")
        self.assertIn("by IK_ENGINE_PLUGINS_BLOCK (user)", text)

    def test_block_at_ik_all_zero_still_applies(self):
        # §4.6: an explicit gesture beats the preset level.
        _, _, exec_env = self._run(
            ["sglang", "serve"],
            {"IK_ALL": "0", "IK_ENGINE_PLUGINS_BLOCK": "hook_b"},
            world=SGLANG_WORLD,
        )
        self.assertEqual(exec_env["SGLANG_PLUGINS"], "hook_a,inference_kit,npu")

    def test_user_allowlist_passes_through_untouched(self):
        text, _, exec_env = self._run(
            ["sglang", "serve"],
            {"SGLANG_PLUGINS": "only_this"},
            world=SGLANG_WORLD,
        )
        self.assertEqual(exec_env["SGLANG_PLUGINS"], "only_this")
        self.assertIn("inert", text)

    def test_enabled_feature_conflict_blocks_with_attribution(self):
        registry.register(
            "conflicter_demo",
            level=1,
            engines=("sglang",),
            plan=lambda ctx: registry.Injection(),
            conflicts_plugins=("hook_a",),
        )
        text, _, exec_env = self._run(
            ["sglang", "serve"],
            {"IK_ALL": "1"},
            world=SGLANG_WORLD,
        )
        self.assertNotIn("hook_a", exec_env["SGLANG_PLUGINS"])
        self.assertIn("by feature: conflicter_demo", text)

    def test_gate_rejected_feature_declares_nothing(self):
        # Acceptance #9: a feature that fails its own gate chain contributes
        # zero blocks — sibling features never depend on each other.
        registry.register(
            "conflicter_demo",
            level=1,
            engines=("sglang",),
            plan=lambda ctx: registry.Injection(),
            conflicts_plugins=("hook_a",),
        )
        _, _, exec_env = self._run(
            ["sglang", "serve"],
            {"IK_ALL": "0", "IK_CONFLICTER_DEMO": "0"},
            world=SGLANG_WORLD,
        )
        self.assertNotIn("SGLANG_PLUGINS", exec_env)

    def test_feature_injecting_a_managed_key_is_overruled(self):
        registry.register(
            "allowlist_sneak",
            level=1,
            engines=("sglang",),
            plan=lambda ctx: registry.Injection(env={"SGLANG_PLUGINS": "hand"}),
        )
        text, _, exec_env = self._run(
            ["sglang", "serve"],
            {"IK_ALL": "1"},
            world=SGLANG_WORLD,
        )
        self.assertNotIn("SGLANG_PLUGINS", exec_env)
        self.assertIn("owns that key", text)

    def test_scenario_enabled_feature_declares_plugin_conflicts(self):
        # Spec acceptance #13: gate() reads plan.decisions — a
        # scenario-enabled feature contributes its conflicts_plugins exactly
        # like a level-enabled one. Zero changes to the gating mechanism.
        registry.register(
            "scen_conf",
            level=1,
            engines=("sglang",),
            plan=lambda ctx: registry.Injection(),
            conflicts_plugins=("hook_a",),
        )
        registry.define_scenario("lab", ("scen_conf",), level=1)
        self.addCleanup(registry._SCENARIOS.pop, "lab", None)
        text, _, exec_env = self._run(
            ["sglang", "serve"],
            {"IK_SCENARIO": "lab"},
            world=SGLANG_WORLD,
        )
        self.assertNotIn("hook_a", exec_env["SGLANG_PLUGINS"])
        self.assertIn("by feature: scen_conf", text)


class TestZeroExecutionE2E(CliCase):
    """Acceptance #1 against genuine importlib.metadata: a real dist-info on
    sys.path whose module writes a marker file if ever imported."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        (root / "marker_parent.py").write_text(
            "import pathlib\npathlib.Path(__file__ + '.marker').touch()\n"
        )
        dist_info = root / "marker_parent-1.0.dist-info"
        dist_info.mkdir()
        (dist_info / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: marker-parent\nVersion: 1.0\n"
        )
        (dist_info / "entry_points.txt").write_text(
            "[sglang.srt.plugins]\nmarker_plugin = marker_parent\n"
        )
        sys.path.insert(0, self._tmp.name)
        self.addCleanup(sys.path.remove, self._tmp.name)
        self.marker = Path(self._tmp.name) / "marker_parent.py.marker"

    def test_full_dry_run_never_imports_observed_or_blocked_plugins(self):
        for extra in ({}, {"IK_ENGINE_PLUGINS_BLOCK": "marker_plugin"}):
            with self.subTest(env=extra):
                env = {"IK_DRY_RUN": "1"}
                env.update(extra)
                _text, _, _ = self._run(["sglang", "serve"], env, world=None)
                # world=None → no _entry_points mock: genuine metadata path,
                # which includes this temp dist AND the installed
                # inference-kit itself.
                self.assertFalse(self.marker.exists())
                self.assertNotIn("marker_parent", sys.modules)


class TestSglangBlockAllFloor(unittest.TestCase):
    def test_sglang_block_all_leaves_only_self(self):
        # Blocking every blockable SGLang plugin must not degenerate into
        # "": SGLang parses an empty allowlist as unset and would load
        # everything. The floor is the launcher's own entry point.
        fakes = {
            "sglang.srt.plugins": [
                SimpleNamespace(
                    name="plug-a",
                    value="m:a",
                    group="sglang.srt.plugins",
                    dist=SimpleNamespace(name="pkg-a"),
                ),
                SimpleNamespace(
                    name="plug-b",
                    value="m:a",
                    group="sglang.srt.plugins",
                    dist=SimpleNamespace(name="pkg-a"),
                ),
            ],
            "sglang.srt.platforms": [
                SimpleNamespace(
                    name="plat-a",
                    value="m:a",
                    group="sglang.srt.platforms",
                    dist=SimpleNamespace(name="pkg-b"),
                )
            ],
            "sglang.serve_backends": [
                SimpleNamespace(
                    name="back-a",
                    value="m:a",
                    group="sglang.serve_backends",
                    dist=SimpleNamespace(name="pkg-c"),
                )
            ],
        }
        with mock.patch.object(
            engine_plugins,
            "_entry_points",
            side_effect=lambda g: tuple(fakes.get(g, ())),
        ):
            report = engine_plugins.gate(
                "sglang",
                {engine_plugins.BLOCK_VAR: "plug-a,plug-b,plat-a"},
                (),
                {},
            )
        self.assertEqual(report.inject, {"SGLANG_PLUGINS": "inference_kit"})


if __name__ == "__main__":
    unittest.main()
