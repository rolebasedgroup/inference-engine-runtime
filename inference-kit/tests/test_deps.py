import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from inference_kit import deps


class TestMissing(unittest.TestCase):
    def test_present_package_is_not_reported(self):
        with mock.patch.object(deps, "locate", return_value=object()):
            self.assertEqual(deps.missing({"demo.pkg": "demo-pkg"}), {})

    def test_absent_package_is_reported_with_its_install_spec(self):
        with mock.patch.object(deps, "locate", return_value=None):
            self.assertEqual(deps.missing({"demo.pkg": "demo-pkg"}), {"demo.pkg": "demo-pkg"})

    def test_only_absent_entries_are_reported(self):
        present = {"demo.present": object()}
        with mock.patch.object(deps, "locate", side_effect=present.get):
            missing = deps.missing({"demo.present": "demo-present", "demo.absent": "demo-absent"})
        self.assertEqual(missing, {"demo.absent": "demo-absent"})

    def test_probe_failure_counts_as_missing(self):
        with mock.patch.object(deps, "locate", side_effect=ValueError("finder broke")):
            self.assertEqual(deps.missing({"demo.pkg": "demo-pkg"}), {"demo.pkg": "demo-pkg"})

    def test_empty_requires_never_probes(self):
        with mock.patch.object(deps, "locate") as probe:
            self.assertEqual(deps.missing({}), {})
        probe.assert_not_called()

    def test_real_probe_distinguishes_stdlib_from_an_absent_package(self):
        missing = deps.missing({"json": "json", "ik_no_such_module_xyz": "nope"})
        self.assertEqual(missing, {"ik_no_such_module_xyz": "nope"})


class TestLocate(unittest.TestCase):
    """The probe runs in the launcher, which must never import engine code."""

    BROKEN_INIT = 'raise RuntimeError("parent __init__ must never run")\n'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        patcher = mock.patch.object(sys, "path", [tmp.name, *sys.path])
        patcher.start()
        self.addCleanup(patcher.stop)

    def package(self, relative, init="", root=None):
        directory = (root or self.root) / relative
        directory.mkdir(parents=True)
        if init is not None:
            (directory / "__init__.py").write_text(init)

    def add_search_root(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(sys, "path", [tmp.name, *sys.path])
        patcher.start()
        self.addCleanup(patcher.stop)
        return Path(tmp.name)

    def test_dotted_name_is_located_without_importing_its_parent(self):
        self.package("ik_probe", init=self.BROKEN_INIT)
        self.package("ik_probe/leaf")

        self.assertIsNotNone(deps.locate("ik_probe.leaf"))
        self.assertNotIn("ik_probe", sys.modules)

    def test_nested_dotted_name_is_located(self):
        self.package("ik_probe", init=self.BROKEN_INIT)
        self.package("ik_probe/mid", init=self.BROKEN_INIT)
        self.package("ik_probe/mid/leaf")

        self.assertIsNotNone(deps.locate("ik_probe.mid.leaf"))
        self.assertNotIn("ik_probe", sys.modules)
        self.assertNotIn("ik_probe.mid", sys.modules)

    def test_submodule_of_a_namespace_package_is_located(self):
        self.package("ik_probe", init=None)
        self.package("ik_probe/leaf")

        self.assertIsNotNone(deps.locate("ik_probe.leaf"))

    def test_namespace_package_nested_in_a_namespace_package_is_located(self):
        # opentelemetry / opentelemetry.sdk are both namespace packages.
        self.package("ik_probe", init=None)
        self.package("ik_probe/outer", init=None)
        self.package("ik_probe/outer/leaf")

        self.assertIsNotNone(deps.locate("ik_probe.outer.leaf"))
        self.assertNotIn("ik_probe", sys.modules)

    def test_namespace_package_split_across_search_roots_is_located(self):
        other = self.add_search_root()
        self.package("ik_probe", init=None)
        self.package("ik_probe/middle", init=None)
        self.package("ik_probe/middle", init=None, root=other)
        self.package("ik_probe/middle/leaf", root=other)

        spec = deps.locate("ik_probe.middle.leaf")

        self.assertIsNotNone(spec)
        self.assertEqual(
            list(spec.submodule_search_locations),
            [str(other / "ik_probe" / "middle" / "leaf")],
        )
        self.assertNotIn("ik_probe", sys.modules)

    def test_locations_that_are_not_paths_are_skipped(self):
        self.package("ik_probe", init=None)
        self.package("ik_probe/leaf")

        found = deps._find_under(
            "ik_probe.leaf", [b"/not a path entry", str(self.root / "ik_probe")]
        )

        self.assertIsNotNone(found)

    def test_path_hook_that_returns_no_finder_is_skipped(self):
        self.package("ik_probe", init=None)
        self.package("ik_probe/leaf")
        patcher = mock.patch.object(sys, "path_hooks", [lambda entry: None, *sys.path_hooks])
        patcher.start()
        self.addCleanup(patcher.stop)

        found = deps._find_under("ik_probe.leaf", [str(self.root / "ik_probe")])

        self.assertIsNotNone(found)

    def test_absent_submodule_under_a_present_package_is_not_located(self):
        self.package("ik_probe", init=self.BROKEN_INIT)

        self.assertIsNone(deps.locate("ik_probe.nope"))
        self.assertNotIn("ik_probe", sys.modules)

    def test_name_that_only_exists_after_a_parent_import_is_not_located(self):
        # os.path is registered in sys.modules by os/__init__.py; locating it
        # would mean importing os. A skipped feature is the accepted cost.
        self.assertIsNone(deps.locate("os.path"))

    def test_child_of_a_plain_module_is_not_located(self):
        (self.root / "ik_probe.py").write_text("x = 1\n")

        self.assertIsNone(deps.locate("ik_probe.nope"))

    def test_missing_does_not_import_the_parent_of_a_dotted_name(self):
        self.package("ik_probe", init=self.BROKEN_INIT)
        self.package("ik_probe/leaf")

        self.assertEqual(deps.missing({"ik_probe.leaf": "ik-probe"}), {})
        self.assertEqual(deps.missing({"ik_probe.nope": "ik-probe"}), {"ik_probe.nope": "ik-probe"})
        self.assertNotIn("ik_probe", sys.modules)


class TestDescribe(unittest.TestCase):
    def test_names_the_spec_its_modules_and_the_install_command(self):
        text = deps.describe({"opentelemetry.sdk.trace": "sglang[tracing]"})
        self.assertEqual(
            text,
            "sglang[tracing] not installed (opentelemetry.sdk.trace); "
            "pip install 'sglang[tracing]'",
        )

    def test_modules_sharing_a_spec_are_listed_together(self):
        text = deps.describe({"a.b": "pkg", "a.c": "pkg"})
        self.assertEqual(text, "pkg not installed (a.b, a.c); pip install pkg")

    def test_distinct_specs_get_one_install_command(self):
        text = deps.describe({"a": "pkg-a", "b": "pkg-b"})
        self.assertEqual(
            text,
            "pkg-a not installed (a); pkg-b not installed (b); pip install pkg-a pkg-b",
        )

    def test_nothing_missing_describes_nothing(self):
        self.assertEqual(deps.describe({}), "")


if __name__ == "__main__":
    unittest.main()
