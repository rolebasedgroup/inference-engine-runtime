import unittest
from unittest import mock

from inference_kit import engines


class TestDetect(unittest.TestCase):
    def test_console_scripts(self):
        self.assertEqual(engines.detect(["sglang", "serve", "--tp", "8"]), "sglang")
        self.assertEqual(engines.detect(["vllm", "serve", "Qwen/Qwen3-8B"]), "vllm")

    def test_absolute_path_to_console_script(self):
        self.assertEqual(engines.detect(["/usr/local/bin/sglang", "serve"]), "sglang")

    def test_dash_m(self):
        self.assertEqual(
            engines.detect(["python", "-m", "sglang.launch_server", "--tp", "8"]),
            "sglang",
        )
        self.assertEqual(
            engines.detect(
                [
                    "python3",
                    "-m",
                    "vllm.entrypoints.openai.api_server",
                    "--port",
                    "8000",
                ]
            ),
            "vllm",
        )

    def test_dash_m_attached(self):
        self.assertEqual(engines.detect(["python", "-msglang.launch_server"]), "sglang")

    def test_dash_m_only_trusted_for_interpreters(self):
        # Another tool's -m must not be read as a Python module.
        self.assertIsNone(engines.detect(["some-tool", "-m", "sglang.launch_server"]))

    def test_unrecognized_returns_none(self):
        # Each of these must degrade to a plain passthrough, not a wrong guess.
        for argv in (
            [],
            ["bash", "-c", "sglang serve"],
            ["my-wrapper.sh", "--engine", "sglang"],
            ["python", "train.py"],
            ["python", "-m"],
            ["python", "-m", "torch.distributed.run"],
        ):
            with self.subTest(argv=argv):
                self.assertIsNone(engines.detect(argv))


class TestInstalledVersion(unittest.TestCase):
    def test_reads_the_installed_distribution(self):
        with mock.patch("importlib.metadata.version", return_value="0.5.18"):
            self.assertEqual(engines.installed_version("sglang"), "0.5.18")

    def test_absent_distribution_is_none_not_an_error(self):
        from importlib.metadata import PackageNotFoundError

        with mock.patch("importlib.metadata.version", side_effect=PackageNotFoundError):
            self.assertIsNone(engines.installed_version("vllm"))

    def test_broken_metadata_is_none_not_an_error(self):
        with mock.patch("importlib.metadata.version", side_effect=RuntimeError):
            self.assertIsNone(engines.installed_version("vllm"))


if __name__ == "__main__":
    unittest.main()
