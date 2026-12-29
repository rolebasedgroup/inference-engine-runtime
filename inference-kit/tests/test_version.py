import unittest

from inference_kit import version


class TestParseVersion(unittest.TestCase):
    def test_plain_release(self):
        self.assertEqual(version.parse_version("0.19.2"), (0, 19, 2))

    def test_prerelease_suffix(self):
        # An rc of X.Y.Z carries the features of that cycle; treating it as
        # X.Y.Z is the conservative direction for "has the mechanism".
        self.assertEqual(version.parse_version("0.19.2rc1"), (0, 19, 2))

    def test_dev_and_local_segments(self):
        self.assertEqual(version.parse_version("0.5.18.dev12+g9f3c"), (0, 5, 18))

    def test_short_release(self):
        self.assertEqual(version.parse_version("0.6"), (0, 6))

    def test_garbage_is_none(self):
        for raw in (None, "", "unknown", "nightly"):
            with self.subTest(raw=raw):
                self.assertIsNone(version.parse_version(raw))


class TestIsFinalRelease(unittest.TestCase):
    def test_numeric_components_are_final(self):
        self.assertTrue(version.is_final_release("0.5.8"))
        self.assertTrue(version.is_final_release("0.6"))

    def test_post_release_is_final(self):
        # Cut from the released X.Y.Z, so it carries everything X.Y.Z shipped.
        self.assertTrue(version.is_final_release("0.5.8.post1"))

    def test_prerelease_dev_and_local_suffixes_are_not_final(self):
        for raw in (
            "0.5.8rc1",
            "0.5.18.dev12+g9f3c",
            "0.20.2+local",
            "0.5.8.post1.dev2",
        ):
            with self.subTest(raw=raw):
                self.assertFalse(version.is_final_release(raw))

    def test_absent_version_is_not_final(self):
        for raw in (None, ""):
            with self.subTest(raw=raw):
                self.assertFalse(version.is_final_release(raw))


if __name__ == "__main__":
    unittest.main()
