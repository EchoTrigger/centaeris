import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("ci", Path(__file__).with_name("ci.py"))
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)


class PortableGateTests(unittest.TestCase):
    def test_worker_sdk_gate_requires_locked_install_and_propagates_test_failure(self):
        for platform in ("win32", "linux", "darwin"):
            calls = []
            def run(args, **kwargs):
                calls.append(args)
                if "--json" in args:
                    return self.tree()
                if args[-1] == "test":
                    raise RuntimeError("worker suite failed")
            with self.assertRaisesRegex(RuntimeError, "worker suite failed"):
                ci.run_gate("Worker", run, platform=platform)
            pnpm = "pnpm.cmd" if platform == "win32" else "pnpm"
            commands = [call[3:] for call in calls if call[0] == pnpm]
            self.assertEqual(commands, [["install", "--frozen-lockfile"],
                ["list", "--prod", "--depth", "Infinity", "--json"],
                ["run", "typecheck"], ["run", "test"]])

    @staticmethod
    def tree(**extras):
        deps = {"@openai/agents": {}, "@anthropic-ai/sandbox-runtime": {}, "zod": {}, **extras}
        return json.dumps([{"name": "@centaeris/agent-worker", "dependencies": deps}])

    def test_worker_rejects_direct_and_transitive_retired_runtime_dependencies(self):
        for dep in ({"@centaeris/sdk": {}}, {"bridge": {"dependencies": {"@centaeris/core": {}}}}):
            with self.assertRaisesRegex(RuntimeError, "Retired execution dependency"):
                ci.check_worker_dependencies(self.tree(**dep))
        for invalid in ("[]", '[{"name":"@centaeris/agent-worker","dependencies":{}}]'):
            with self.assertRaises(RuntimeError):
                ci.check_worker_dependencies(invalid)

    def test_license_metadata_checks_work_without_cargo_or_cached_dependencies(self):
        with tempfile.TemporaryDirectory(dir=ci.ROOT) as cargo_home:
            result = subprocess.run(
                [ci.sys.executable, "-B", str(Path(__file__).with_name("test_product_licensing.py"))],
                env={**os.environ, "PATH": "", "CARGO_HOME": cargo_home,
                     "RUSTUP_AUTO_INSTALL": "0"},
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_source_includes_installer_licenses_and_worker_behavior(self):
        calls = []
        def record(args, **kwargs):
            calls.append(args)
            return self.tree() if "--json" in args else ""
        ci.run_gate("Source", record, platform="linux")
        for script in ("scripts/test_product_licensing.py", "scripts/test_product_version.py",
                       "scripts/test_products.py", "test_runner.py"):
            self.assertTrue(any(script in cmd for cmd in calls), script)
        self.assertIn(["pnpm", "--filter", "@centaeris/agent-worker", "run", "test"], calls)
        self.assertIn(["node", "scripts/visualization-contract.mjs", "--check"], calls)

    def test_node_source_gate_checks_lint_and_licenses(self):
        calls = []
        ci.run_gate("Node", lambda args, **kw: calls.append(args) or "", platform="linux")
        self.assertIn(["pnpm", "run", "lint:ui"], calls)
        self.assertIn(["node", "--test", "scripts/system-skills.test.mjs", "scripts/product-licenses.test.mjs"], calls)
        self.assertFalse(any("smoke:window" in c for c in calls))
        self.assertNotIn([ci.sys.executable, "-B", "scripts/check_core_dependencies.py"], calls)
        self.assertNotIn([ci.sys.executable, "-B", "scripts/test_core_dependencies.py"], calls)

    def test_node_gate_checks_shared_visualization_types(self):
        calls = []
        ci.run_gate("Node", lambda args, **kw: calls.append(args) or "", platform="linux")
        self.assertIn(["pnpm", "--filter", "@centaeris/visuals", "run", "typecheck"], calls)

    def test_node_gate_checks_shared_frontend_types(self):
        calls = []
        ci.run_gate("Node", lambda args, **kw: calls.append(args) or "", platform="linux")
        self.assertIn(["pnpm", "--filter", "@centaeris/ui", "run", "typecheck"], calls)

    def test_node_gate_uses_a_frozen_pnpm_install_on_every_platform(self):
        for platform, command in (("win32", "pnpm.cmd"), ("linux", "pnpm"), ("darwin", "pnpm")):
            calls = []
            ci.run_gate("Node", lambda args, **kw: calls.append(args) or "", platform=platform)
            self.assertIn([command, "install", "--frozen-lockfile"], calls)
            self.assertFalse(any(c[0] in ("npm", "npm.cmd") for c in calls))

    def test_failure_stops_before_later_commands(self):
        calls = []
        def fail(args, **kwargs):
            calls.append(args)
            raise RuntimeError("failed child")
        with self.assertRaisesRegex(RuntimeError, "failed child"):
            ci.run_gate("Worker", fail)
        self.assertEqual(len(calls), 1)

    def test_unknown_stage_fails_before_running_commands(self):
        with self.assertRaises(ValueError):
            ci.run_gate("Release", lambda *args, **kw: self.fail("must not execute"))


if __name__ == "__main__":
    unittest.main()
