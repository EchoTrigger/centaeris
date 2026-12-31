"""Verify first-party product metadata and lockfile parity."""
import ast
import json
from pathlib import Path
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[2]

VERSION = json.loads((ROOT / "package.json").read_text(encoding="utf-8"))["version"]


class ProductVersionTests(unittest.TestCase):
    def test_advertised_service_versions_match_product(self):
        for path, factory in [("packages/workspace/api/api/ninja_api.py", "NinjaAPI"),
                              ("packages/workspace/api/app_core/platform_mcp.py", "Server")]:
            tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
            versions = [keyword.value.value for call in ast.walk(tree)
                        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
                        and call.func.id == factory for keyword in call.keywords
                        if keyword.arg == "version" and isinstance(keyword.value, ast.Constant)]
            self.assertEqual(versions, [VERSION], path)

    def test_metadata_and_lockfiles_agree(self):
        root = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        projects = [root] + [tomllib.loads((ROOT / member / "pyproject.toml").read_text(encoding="utf-8")) for member in root["tool"]["uv"]["workspace"]["members"]]
        python_names = {project["project"]["name"] for project in projects}
        for project in projects:
            self.assertEqual(project["project"]["version"], VERSION)
        uv = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
        locked = {p["name"]: p["version"] for p in uv["package"] if p["name"] in python_names}
        self.assertEqual(locked, dict.fromkeys(python_names, VERSION))


if __name__ == "__main__":
    unittest.main()
