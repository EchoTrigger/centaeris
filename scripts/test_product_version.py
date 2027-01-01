"""Keep first-party release metadata and locked package versions in sync."""

import json
from pathlib import Path
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ProductVersionTests(unittest.TestCase):
    def test_installer_and_node_metadata_match_the_release(self):
        version = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))["version"]
        installer = ROOT / "packages/workspace/installer"
        package = tomllib.loads((installer / "Cargo.toml").read_text(encoding="utf-8"))["package"]
        self.assertEqual(package["version"], version)
        lock = tomllib.loads((installer / "Cargo.lock").read_text(encoding="utf-8"))
        self.assertEqual([p["version"] for p in lock["package"] if p["name"] == package["name"]], [version])
        for manifest in [ROOT / "package.json", *(ROOT / "packages").glob("*/package.json"), *(ROOT / "packages/workspace").glob("*/package.json")]:
            package = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(package["version"], version, str(manifest))



if __name__ == "__main__":
    unittest.main()
