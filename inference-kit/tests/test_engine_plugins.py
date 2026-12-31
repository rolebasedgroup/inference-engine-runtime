import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from inference_kit import engine_plugins
from inference_kit.engines import SGLANG, VLLM
from inference_kit.registry import Feature, Injection


def fake_ep(name, group, dist="some-pkg"):
    """A stand-in entry point. ``load`` is a bomb: enumeration must never
    touch it, and if it ever did the AssertionError names the sin."""
    return SimpleNamespace(
        name=name,
        value="fake_mod:attr",
        group=group,
        dist=SimpleNamespace(name=dist) if dist else None,
        load=mock.Mock(side_effect=AssertionError("enumeration must never load")),
    )


class TestGateReportModel(unittest.TestCase):
    def test_empty_report_is_quiet(self):
        self.assertTrue(engine_plugins.GateReport().is_quiet)

    def test_any_content_breaks_quiet(self):
        entry = engine_plugins.PluginEntry("p", "g", "", True)
        request = engine_plugins.BlockRequest("p", "src")
        for report in (
            engine_plugins.GateReport(entries=(entry,)),
            engine_plugins.GateReport(inject={"SGLANG_PLUGINS": "x"}),
            engine_plugins.GateReport(warnings=("w",)),
            engine_plugins.GateReport(unreachable=((request, "reason"),)),
        ):
            self.assertFalse(report.is_quiet)


class TestEnumerate(unittest.TestCase):
    def _enumerate(self, engine, world):
        with mock.patch.object(
            engine_plugins,
            "_entry_points",
            side_effect=lambda g: world.get(g, ()),
        ):
            return engine_plugins.enumerate_plugins(engine)

    def test_sglang_groups_and_blockability(self):
        world = {
            "sglang.srt.plugins": [fake_ep("hook_a", "sglang.srt.plugins", dist="pkg-a")],
            "sglang.srt.platforms": [fake_ep("npu", "sglang.srt.platforms", dist="pkg-npu")],
            "sglang.serve_backends": [fake_ep("rt_x", "sglang.serve_backends", dist="pkg-x")],
        }
        entries = self._enumerate(SGLANG, world)
        self.assertEqual(
            [(e.name, e.group, e.dist, e.blockable) for e in entries],
            [
                ("hook_a", "sglang.srt.plugins", "pkg-a", True),
                ("npu", "sglang.srt.platforms", "pkg-npu", True),
                ("rt_x", "sglang.serve_backends", "pkg-x", False),
            ],
        )

    def test_vllm_groups_and_blockability(self):
        world = {
            "vllm.general_plugins": [fake_ep("gen", "vllm.general_plugins")],
            "vllm.platform_plugins": [fake_ep("plat", "vllm.platform_plugins")],
            "vllm.io_processor_plugins": [fake_ep("io", "vllm.io_processor_plugins")],
            "vllm.stat_logger_plugins": [fake_ep("stat", "vllm.stat_logger_plugins")],
            "vllm.endpoint_plugins": [fake_ep("endp", "vllm.endpoint_plugins")],
            "vllm.logits_processors": [fake_ep("logits", "vllm.logits_processors")],
        }
        entries = self._enumerate(VLLM, world)
        by_group = {e.group: e.blockable for e in entries}
        self.assertEqual(
            by_group,
            {
                "vllm.general_plugins": True,
                "vllm.platform_plugins": True,
                "vllm.io_processor_plugins": True,
                "vllm.stat_logger_plugins": True,
                "vllm.endpoint_plugins": False,
                "vllm.logits_processors": False,
            },
        )

    def test_unknown_or_missing_engine_is_empty(self):
        self.assertEqual(engine_plugins.enumerate_plugins(None), ())
        self.assertEqual(engine_plugins.enumerate_plugins("tvm"), ())

    def test_never_loads_entry_points(self):
        world = {
            "sglang.srt.plugins": [
                fake_ep("a", "sglang.srt.plugins"),
                fake_ep("b", "sglang.srt.plugins"),
            ]
        }
        entries = self._enumerate(SGLANG, world)
        self.assertEqual(len(entries), 2)  # enumerated without touching load
        for eps in world.values():
            for ep in eps:
                ep.load.assert_not_called()

    def test_names_sorted_within_group_and_missing_dist_is_blank(self):
        world = {
            "sglang.srt.plugins": [
                fake_ep("zeta", "sglang.srt.plugins"),
                fake_ep("alpha", "sglang.srt.plugins", dist=None),
            ]
        }
        entries = self._enumerate(SGLANG, world)
        self.assertEqual([e.name for e in entries], ["alpha", "zeta"])
        self.assertEqual(entries[0].dist, "")


class TestRealMetadata(unittest.TestCase):
    """Genuine importlib.metadata path: a temp dist on sys.path. No mocks."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        # Importable module. Its import would be a visible side effect; the
        # assertion is that enumeration never causes it.
        (root / "fake_engine_plugin.py").write_text("VALUE = 'imported'\n")
        dist_info = root / "fake_engine_plugin-1.0.dist-info"
        dist_info.mkdir()
        (dist_info / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: fake-engine-plugin\nVersion: 1.0\n"
        )
        (dist_info / "entry_points.txt").write_text(
            "[sglang.srt.plugins]\nfake_plugin = fake_engine_plugin:VALUE\n"
        )
        sys.path.insert(0, self._tmp.name)
        self.addCleanup(sys.path.remove, self._tmp.name)

    def test_enumerates_from_real_metadata_without_importing(self):
        entries = engine_plugins.enumerate_plugins(SGLANG)
        # inference-kit itself is installed in this venv and registers an
        # sglang.srt.plugins entry point, so filter rather than compare sets.
        fake = [e for e in entries if e.name == "fake_plugin"]
        self.assertEqual(len(fake), 1)
        self.assertEqual(fake[0].dist, "fake-engine-plugin")
        self.assertTrue(fake[0].blockable)
        self.assertNotIn("fake_engine_plugin", sys.modules)


SGLANG_WORLD = {
    "sglang.srt.plugins": [
        fake_ep("hook_a", "sglang.srt.plugins"),
        fake_ep("hook_b", "sglang.srt.plugins"),
    ],
    "sglang.srt.platforms": [fake_ep("npu", "sglang.srt.platforms")],
}


VLLM_WORLD = {
    "vllm.general_plugins": [fake_ep("gen_a", "vllm.general_plugins")],
    "vllm.platform_plugins": [fake_ep("gen_b", "vllm.platform_plugins")],
    "vllm.endpoint_plugins": [fake_ep("endp", "vllm.endpoint_plugins")],
}


def gating(world, engine=SGLANG, env=None, features=(), feature_env=None):
    with mock.patch.object(
        engine_plugins,
        "_entry_points",
        side_effect=lambda g: world.get(g, ()),
    ):
        return engine_plugins.gate(engine, env or {}, features, feature_env or {})


def demo_feature(conflicts=(), name="mx_demo"):
    return Feature(
        name=name,
        level=1,
        engines=frozenset({SGLANG}),
        plan=lambda ctx: Injection(),
        conflicts_plugins=frozenset(conflicts),
    )


class TestGateNoRequests(unittest.TestCase):
    def test_no_requests_inject_nothing(self):
        report = gating(SGLANG_WORLD)
        self.assertEqual(report.inject, {})
        self.assertEqual(report.blocked, ())
        self.assertEqual(report.warnings, ())


class TestGateUserBlocks(unittest.TestCase):
    def test_block_is_honored_with_self_exemption_and_sorted_join(self):
        report = gating(SGLANG_WORLD, env={engine_plugins.BLOCK_VAR: "hook_a"})
        self.assertEqual([r.name for r in report.blocked], ["hook_a"])
        self.assertEqual(report.blocked[0].source, "IK_ENGINE_PLUGINS_BLOCK (user)")
        self.assertEqual(report.inject, {"SGLANG_PLUGINS": "hook_b,inference_kit,npu"})

    def test_typo_is_warned_and_dropped_not_fatal(self):
        report = gating(SGLANG_WORLD, env={engine_plugins.BLOCK_VAR: "hook_a,ghost_plugin"})
        self.assertEqual([r.name for r in report.blocked], ["hook_a"])
        self.assertEqual([r.name for r in report.unknown], ["ghost_plugin"])
        self.assertTrue(any("ghost_plugin" in w for w in report.warnings))
        self.assertEqual(report.inject["SGLANG_PLUGINS"], "hook_b,inference_kit,npu")

    def test_self_block_is_refused(self):
        report = gating(SGLANG_WORLD, env={engine_plugins.BLOCK_VAR: "inference_kit"})
        self.assertEqual(report.blocked, ())
        self.assertEqual([r.name for r in report.refused], ["inference_kit"])
        self.assertEqual(report.inject, {})
        self.assertTrue(any("refused" in w for w in report.warnings))

    def test_ik_all_zero_does_not_disarm_an_explicit_block(self):
        # §4.6 (confirmed): an explicit gesture beats the preset level.
        report = gating(
            SGLANG_WORLD,
            env={engine_plugins.BLOCK_VAR: "hook_a", "IK_ALL": "0"},
        )
        self.assertEqual(report.inject, {"SGLANG_PLUGINS": "hook_b,inference_kit,npu"})


class TestGateFeatureDeclarations(unittest.TestCase):
    def test_enabled_feature_conflicts_are_honored_with_attribution(self):
        report = gating(SGLANG_WORLD, features=(demo_feature(conflicts=("hook_a",)),))
        self.assertEqual([r.name for r in report.blocked], ["hook_a"])
        self.assertEqual(report.blocked[0].source, "feature: mx_demo")

    def test_unblockable_group_request_is_warned_not_blocked(self):
        world = dict(SGLANG_WORLD)
        world["sglang.serve_backends"] = [fake_ep("rt_x", "sglang.serve_backends")]
        report = gating(world, env={engine_plugins.BLOCK_VAR: "rt_x"})
        self.assertEqual(report.blocked, ())
        self.assertEqual([r.name for r in report.unblockable], ["rt_x"])
        self.assertEqual(report.inject, {})
        self.assertTrue(any("rt_x" in w for w in report.warnings))

    def test_same_name_from_user_and_feature_is_deduplicated(self):
        report = gating(
            SGLANG_WORLD,
            env={engine_plugins.BLOCK_VAR: "hook_a"},
            features=(demo_feature(conflicts=("hook_a",)),),
        )
        self.assertEqual(len(report.blocked), 1)
        self.assertEqual(report.blocked[0].source, "IK_ENGINE_PLUGINS_BLOCK (user)")


class TestGateUserTakeover(unittest.TestCase):
    def test_user_allowlist_makes_the_mechanism_inert(self):
        report = gating(
            SGLANG_WORLD,
            env={
                "SGLANG_PLUGINS": "only_this",
                engine_plugins.BLOCK_VAR: "hook_a",
            },
        )
        self.assertEqual(report.inject, {})
        self.assertEqual(report.blocked, ())
        self.assertTrue(any("inert" in w for w in report.warnings))

    def test_takeover_warns_when_self_is_not_in_the_user_list(self):
        report = gating(SGLANG_WORLD, env={"SGLANG_PLUGINS": "only_this"})
        self.assertTrue(any("inference_kit" in w for w in report.warnings))

    def test_takeover_with_self_named_is_a_single_warning(self):
        report = gating(SGLANG_WORLD, env={"SGLANG_PLUGINS": "inference_kit,only_this"})
        self.assertEqual(len(report.warnings), 1)


class TestGateVllmSemantics(unittest.TestCase):
    def test_blocking_everything_injects_empty_string(self):
        # vLLM parses "" as a list matching nothing: block all — the exact
        # opposite of SGLang, where "" would mean "load everything".
        report = gating(
            VLLM_WORLD,
            engine=VLLM,
            env={engine_plugins.BLOCK_VAR: "gen_a,gen_b"},
        )
        self.assertEqual(report.inject, {"VLLM_PLUGINS": ""})

    def test_endpoint_name_crosstalk_is_warned(self):
        world = dict(VLLM_WORLD)
        world["vllm.general_plugins"] = [
            *VLLM_WORLD["vllm.general_plugins"],
            fake_ep("endp", "vllm.general_plugins"),
        ]
        report = gating(world, engine=VLLM, env={engine_plugins.BLOCK_VAR: "gen_a"})
        self.assertIn("endp", report.inject["VLLM_PLUGINS"])
        self.assertTrue(any("endp" in w for w in report.warnings))

    def test_endpoint_block_request_is_a_no_op_with_honest_wording(self):
        report = gating(VLLM_WORLD, engine=VLLM, env={engine_plugins.BLOCK_VAR: "endp"})
        self.assertEqual(report.blocked, ())
        self.assertEqual(report.inject, {})
        self.assertEqual([r.name for r in report.unblockable], ["endp"])
        self.assertTrue(any("engine's default" in w for w in report.warnings))

    def test_same_name_in_blockable_and_unblockable_groups_is_blockable(self):
        # vLLM: a name installed in BOTH vllm.general_plugins (loaded via
        # the allowlist) and vllm.logits_processors (loaded regardless) must
        # classify as blockable: removing it from the allowlist stops the
        # general_plugins load, and the logits group never consults the
        # allowlist for it anyway.
        fakes = {
            "vllm.general_plugins": [fake_ep("dup", "vllm.general_plugins", dist="pkg-a")],
            "vllm.logits_processors": [fake_ep("dup", "vllm.logits_processors", dist="pkg-a")],
        }
        report = gating(fakes, engine=VLLM, env={engine_plugins.BLOCK_VAR: "dup"})
        self.assertEqual([r.name for r in report.blocked], ["dup"])
        self.assertEqual(report.unblockable, ())
        self.assertIn("VLLM_PLUGINS", report.inject)
        self.assertNotIn("dup", report.inject["VLLM_PLUGINS"])
        # Blocking only filters the allowlist-loaded groups: the same name
        # still loads via the unfiltered group, and that truth lands in
        # unreachable, not warnings.
        self.assertEqual([r.name for r, _ in report.unreachable], ["dup"])
        self.assertIn("vllm.logits_processors", report.unreachable[0][1])
        self.assertFalse(any("logits" in w for w in report.warnings))


class TestUnreachable(unittest.TestCase):
    def test_sgl_platform_selected_name_is_unreachable(self):
        report = gating(
            SGLANG_WORLD,
            env={
                engine_plugins.BLOCK_VAR: "npu",
                "SGLANG_PLATFORM": "npu",
            },
        )
        # Injection still happens (auto-discovery is still filtered)...
        self.assertNotIn("npu", report.inject["SGLANG_PLUGINS"])
        # ...but the explicit selection is named as unreachable.
        self.assertEqual([r.name for r, _ in report.unreachable], ["npu"])
        self.assertIn("SGLANG_PLATFORM", report.unreachable[0][1])
        self.assertFalse(report.is_quiet)

    def test_sgl_platform_other_name_is_not_unreachable(self):
        report = gating(
            SGLANG_WORLD,
            env={
                engine_plugins.BLOCK_VAR: "hook_a",
                "SGLANG_PLATFORM": "npu",
            },
        )
        self.assertEqual(report.unreachable, ())

    def test_vllm_ignores_sgl_platform_entirely(self):
        report = gating(
            VLLM_WORLD,
            engine=VLLM,
            env={
                engine_plugins.BLOCK_VAR: "gen_a",
                "SGLANG_PLATFORM": "gen_a",
            },
        )
        self.assertEqual(report.unreachable, ())

    def test_crosstalk_lands_in_unreachable_not_warnings(self):
        fakes = {
            "vllm.general_plugins": [fake_ep("dup", "vllm.general_plugins", dist="pkg-a")],
            "vllm.logits_processors": [fake_ep("dup", "vllm.logits_processors", dist="pkg-a")],
        }
        report = gating(fakes, engine=VLLM, env={engine_plugins.BLOCK_VAR: "dup"})
        self.assertEqual([r.name for r, _ in report.unreachable], ["dup"])
        self.assertIn("vllm.logits_processors", report.unreachable[0][1])
        self.assertFalse(any("logits" in w for w in report.warnings))

    def test_sgl_platform_and_crosstalk_join_their_reasons(self):
        world = {
            "sglang.srt.plugins": [fake_ep("dup", "sglang.srt.plugins")],
            "sglang.serve_backends": [fake_ep("dup", "sglang.serve_backends")],
        }
        report = gating(
            world,
            env={engine_plugins.BLOCK_VAR: "dup", "SGLANG_PLATFORM": "dup"},
        )
        reasons = report.unreachable[0][1]
        self.assertIn("SGLANG_PLATFORM", reasons)
        self.assertIn("sglang.serve_backends", reasons)
        self.assertIn(" — ", reasons)

    def test_serve_backends_wording_is_selection_not_allowlist(self):
        world = dict(SGLANG_WORLD)
        world["sglang.serve_backends"] = [fake_ep("back", "sglang.serve_backends")]
        report = gating(world, env={engine_plugins.BLOCK_VAR: "back"})
        self.assertEqual([r.name for r in report.unblockable], ["back"])
        self.assertTrue(any("--model-type" in w for w in report.warnings))
        self.assertFalse(any("without the allowlist" in w for w in report.warnings))


class TestGateEnumerationFailure(unittest.TestCase):
    """importlib.metadata can raise (an unreadable dist-info, say) — the
    scan must cost the gating, never the launch."""

    def _gate_with_broken_scan(self, env=None, features=()):
        with mock.patch.object(engine_plugins, "_entry_points", side_effect=OSError("unreadable")):
            return engine_plugins.gate(SGLANG, env or {}, features, {})

    def test_degrades_to_an_inert_report_instead_of_raising(self):
        report = self._gate_with_broken_scan()
        self.assertEqual(report.entries, ())
        self.assertEqual(report.inject, {})
        self.assertEqual(report.blocked, ())
        self.assertFalse(report.is_quiet)
        (warning,) = report.warnings
        self.assertIn("engine-plugin enumeration failed", warning)
        self.assertIn("OSError", warning)
        self.assertIn("inert", warning)

    def test_pending_block_requests_are_named_not_swallowed(self):
        # An explicit gesture that had no effect must not become a generic
        # "inert" line the operator has to decode — same bar as the
        # unknown-name warning.
        report = self._gate_with_broken_scan(env={engine_plugins.BLOCK_VAR: "hook_a"})
        self.assertEqual(report.inject, {})
        self.assertIn("hook_a", report.warnings[0])


class TestGateMechanismOwnership(unittest.TestCase):
    def test_feature_env_trying_managed_key_is_overruled_with_warning(self):
        report = gating(
            SGLANG_WORLD,
            feature_env={"SGLANG_PLUGINS": "handwritten"},
        )
        self.assertEqual(report.inject, {})
        self.assertTrue(any("SGLANG_PLUGINS" in w and "owns" in w for w in report.warnings))

    def test_engine_none_is_a_empty_report(self):
        report = engine_plugins.gate(None, {engine_plugins.BLOCK_VAR: "hook_a"}, (), {})
        self.assertTrue(report.is_quiet)


class TestAllowlistValueHelper(unittest.TestCase):
    def test_sglang_never_gets_an_empty_string(self):
        self.assertEqual(engine_plugins._allowlist_value(SGLANG, set()), "-")
        self.assertEqual(engine_plugins._allowlist_value(SGLANG, {"b", "a"}), "a,b")

    def test_vllm_empty_means_block_all(self):
        from inference_kit.engines import VLLM

        self.assertEqual(engine_plugins._allowlist_value(VLLM, set()), "")


class TestEntryPoints39Shim(unittest.TestCase):
    def test_dict_style_entry_points_are_supported(self):
        # Python 3.9 returns a plain dict from entry_points(); the shim must
        # read groups via .get and tolerate a missing group.
        world = {"sglang.srt.plugins": (fake_ep("hook_a", "sglang.srt.plugins"),)}
        with mock.patch.object(engine_plugins.metadata, "entry_points", return_value=world):
            entries = engine_plugins.enumerate_plugins(SGLANG)
        self.assertEqual([e.name for e in entries], ["hook_a"])

    def test_dict_style_missing_group_yields_empty(self):
        world = {"some.other.group": ()}
        with mock.patch.object(engine_plugins.metadata, "entry_points", return_value=world):
            self.assertEqual(engine_plugins.enumerate_plugins(SGLANG), ())


if __name__ == "__main__":
    unittest.main()
