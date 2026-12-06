import unittest
from pathlib import Path

from jarvis.plugins import PluginTestHarness


class TemplatePluginTest(unittest.TestCase):
    def test_example(self):
        package = Path(__file__).resolve().parents[1]
        harness = PluginTestHarness(package)
        harness.load()
        self.assertEqual("hello", harness.execute("example.read", {"message": "hello"})["message"])
        harness.shutdown()


if __name__ == "__main__":
    unittest.main()
