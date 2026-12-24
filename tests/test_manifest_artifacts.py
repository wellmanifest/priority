"""The DSL manifest names every source module with its current digest."""
import hashlib
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class ManifestArtifactsTest(unittest.TestCase):
    def setUp(self):
        manifest = json.loads((ROOT / "dsl-manifest.json").read_text(encoding="utf-8"))
        self.digests = {item["path"]: item["digest"] for item in manifest["artifacts"]}

    def test_digests_are_current(self):
        for path, digest in self.digests.items():
            with self.subTest(path):
                actual = hashlib.sha256((ROOT / path).read_bytes()).hexdigest()
                self.assertEqual(digest, "sha256:" + actual)

    def test_every_source_module_is_listed(self):
        modules = {path.relative_to(ROOT).as_posix() for path in (ROOT / "src").rglob("*.py")}
        self.assertEqual(modules - self.digests.keys(), set())


if __name__ == "__main__":
    unittest.main()
