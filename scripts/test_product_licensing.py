"""Check first-party licensing and attribution for the Workspace distribution."""

import json
from pathlib import Path
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ProductLicensingTests(unittest.TestCase):
    def test_installer_is_standalone_and_catalog_retains_its_license_and_notices(self):
        installer = ROOT / "packages/workspace/installer"
        cargo = tomllib.loads((installer / "Cargo.toml").read_text(encoding="utf-8"))
        self.assertEqual(cargo["package"]["license"], "AGPL-3.0-only")
        lock = tomllib.loads((installer / "Cargo.lock").read_text(encoding="utf-8"))
        self.assertEqual([p["name"] for p in lock["package"] if "source" not in p], [cargo["package"]["name"]])
        catalog = ROOT / "packages/model-catalog"
        self.assertEqual((catalog / "LICENSE").read_bytes(), (ROOT / "LICENSE").read_bytes())
        self.assertTrue((catalog / "centaeris_model_catalog/logos/LICENSE").read_bytes())

    def test_product_defaults_remain_agpl(self):
        for manifest in [ROOT / "package.json", *(ROOT / "packages").glob("*/package.json"), *(ROOT / "packages/workspace").glob("*/package.json")]:
            self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["license"],
                             "AGPL-3.0-only", str(manifest))
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        python_manifests = [ROOT / "pyproject.toml", *(
            ROOT / member / "pyproject.toml" for member in project["tool"]["uv"]["workspace"]["members"]
        )]
        for manifest in python_manifests:
            self.assertEqual(tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]["license"],
                             "AGPL-3.0-only", str(manifest))


if __name__ == "__main__":
    unittest.main()
