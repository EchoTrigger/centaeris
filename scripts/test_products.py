"""Exercise product selection without executing external builds."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]


class ProductEntryTests(unittest.TestCase):
    def plan(self, product):
        result = subprocess.run([sys.executable, "scripts/products.py", "build", product, "--dry-run"],
                                cwd=ROOT, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_standalone_installer_builds_from_its_locked_manifest(self):
        self.assertEqual(self.plan("installer"), [
            ["cargo", "build", "--locked", "--manifest-path", "packages/workspace/installer/Cargo.toml"],
        ])

    def test_worker_is_compiled_without_a_rust_build(self):
        commands = self.plan("agent-worker")
        self.assertIn("--frozen-lockfile", commands[0])
        self.assertEqual(commands[-1][1:], ["--filter", "@centaeris/agent-worker", "run", "build"])

    def test_workspace_services_use_their_own_projects(self):
        self.assertEqual(self.plan("api"), [["uv", "sync", "--frozen", "--package", "api"]])
        self.assertEqual(self.plan("document-processor"), [
            ["uv", "sync", "--frozen", "--package", "centaeris-document-processor"],
        ])
        self.assertEqual(self.plan("workspace-images"), [[sys.executable, "scripts/workspace/build.py"]])

    def test_web_build_selects_web_only(self):
        commands = self.plan("web")
        self.assertTrue(any("web" in command for command in commands))
        self.assertFalse(any("packages/desktop" in command for command in commands))

    def test_web_install_includes_its_workspace_dependencies(self):
        commands = self.plan("web")
        install = next(command for command in commands if "install" in command)
        self.assertIn("web...", install)

    def test_unknown_product_fails_without_running_a_build(self):
        for name in ("unknown", "core", "runtime", "tui", "runtime-server", "hosted-execution"):
            with self.subTest(name=name):
                result = subprocess.run([sys.executable, "scripts/products.py", "build", name, "--dry-run"],
                                        cwd=ROOT, capture_output=True)
                self.assertNotEqual(result.returncode, 0)


if __name__ == "__main__":
    unittest.main()
