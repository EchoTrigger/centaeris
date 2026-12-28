import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

spec = importlib.util.spec_from_file_location("ci", Path(__file__).with_name("ci.py"))
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)


class PortableGateTests(unittest.TestCase):
    def test_license_metadata_checks_work_without_cargo_or_cached_dependencies(self):
        with tempfile.TemporaryDirectory(dir=ci.ROOT) as cargo_home:
            result = subprocess.run(
                [ci.sys.executable, "-B", str(Path(__file__).with_name("test_product_licensing.py"))],
                env={**os.environ, "PATH": "", "CARGO_HOME": cargo_home,
                     "RUSTUP_AUTO_INSTALL": "0"},
                capture_output=True, text=True, encoding="utf-8", errors="replace",
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_crate_payload_checks_run_only_after_rust_dependencies_are_prepared(self):
        payload_check = [ci.sys.executable, "-B", "scripts/test_product_licensing.py", "--crate-payloads"]
        for stage in ("Node", "Rust", "Source"):
            calls = []
            ci.run_gate(stage, lambda args, **kw: calls.append(args) or "")
            if stage == "Node":
                self.assertNotIn(payload_check, calls)
            else:
                prepare = ["cargo", "check", "--locked", *ci.package_flags()]
                self.assertIn(payload_check, calls)
                self.assertLess(calls.index(prepare), calls.index(payload_check))

    def test_rust_gate_keeps_focused_and_full_behavioral_gates_on_each_platform(self):
        for platform in ("win32", "darwin", "linux"):
            calls = []
            ci.run_gate("Rust", lambda args, **kw: calls.append(args) or "", platform=platform)
            self.assertIn([ci.sys.executable, "-B", "scripts/check_core_dependencies.py"], calls)
            self.assertIn([ci.sys.executable, "-B", "scripts/test_core_dependencies.py"], calls)
            self.assertIn(["cargo", "check", "--locked", "-p", "centaeris-model-gateway", "--lib"], calls)
            self.assertIn(["cargo", "test", "--locked", "-p", "centaeris-core", "query_loop"], calls)
            self.assertIn([ci.sys.executable, "-B", "-m", "unittest", "discover", "-s",
                           "scripts/harbor", "-p", "test_runner.py"], calls)
            self.assertIn(["cargo", "test", "--locked", "-p", "centaeris-runtime-sqlite", "--test", "core_runtime"], calls)
            self.assertIn(["cargo", "run", "--locked", "-p", "centaeris-cli-runtime", "--bin", "centaeris-runtime-protocol-docs", "--", "--check"], calls)
            self.assertEqual(calls[-1], ["cargo", "test", "--locked", *ci.package_flags()])
            self.assertFalse(any("pwsh" in c for c in calls))
            self.assertFalse(any("runtime_server" in c or "hosted_execution" in c for c in calls))

    def test_node_source_gate_checks_lint_and_licenses(self):
        calls = []
        ci.run_gate("Node", lambda args, **kw: calls.append(args) or "", platform="linux")
        self.assertIn(["pnpm", "run", "lint:ui"], calls)
        self.assertIn(["node", "--test", "scripts/system-skills.test.mjs", "scripts/product-licenses.test.mjs"], calls)
        self.assertIn(["pnpm", "--filter", "@centaeris/sdk", "run", "typecheck"], calls)
        self.assertIn(["pnpm", "--filter", "@centaeris/sdk", "run", "test"], calls)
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
            ci.run_gate("Rust", fail)
        self.assertEqual(len(calls), 1)

    def test_dependency_boundary_rejects_actual_direct_and_transitive_adapters(self):
        for tree in (
            "centaeris-core v0.1.0\n└── rusqlite v0.32.1",
            "centaeris-core v0.1.0\n└── wrapper v0.1.0\n    └── centaeris-runtime-sqlite v0.1.0",
        ):
            with self.subTest(tree=tree):
                calls = []
                def run(args, **kwargs):
                    calls.append(args)
                    return tree if args[:2] == ["cargo", "tree"] else ""
                with self.assertRaisesRegex(RuntimeError, "SQLite"):
                    ci.run_gate("Rust", run)
                self.assertEqual(calls[-1], ["cargo", "tree", "--locked", "-p", "centaeris-core", "--edges", "normal,build,dev"])

    def test_unknown_stage_fails_before_running_commands(self):
        with self.assertRaises(ValueError):
            ci.run_gate("Release", lambda *args, **kw: self.fail("must not execute"))


if __name__ == "__main__":
    unittest.main()
