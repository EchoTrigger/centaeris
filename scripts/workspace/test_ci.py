import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

original_search_path = list(sys.path)
spec = importlib.util.spec_from_file_location("ci", Path(__file__).with_name("ci.py"))
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)


class PortableCITests(unittest.TestCase):
    def test_workspace_harbor_runs_with_pinned_dependency_early_in_support_stage(self):
        harbor = ["uv", "run", "--no-project", "--with", "harbor==0.21.0", "python", "-B",
                  "-m", "unittest", "discover", "-s", "scripts/harbor", "-p", "test_workspace*.py"]
        config = {"services": {"document-processor": {}, "workspace-general": {},
                  "runtime": {"depends_on": {"workspace-general": {"condition": "service_completed_successfully"}}},
                  "material-worker": {"depends_on": {"document-processor": {"condition": "service_completed_successfully"}}}}}
        for stage in ci.STAGES:
            with self.subTest(stage=stage):
                calls = []
                def record(label, args, **kwargs):
                    calls.append(args)
                    return json.dumps(config)
                with patch.object(ci, "run", record):
                    ci.main(stage=stage)
                self.assertEqual(calls.count(harbor), 1 if stage in ("Support", "All") else 0)
                if stage in ("Support", "All"):
                    adapter = calls.index(harbor)
                    self.assertLess(adapter, next(i for i, command in enumerate(calls)
                                                  if "scripts/workspace/python_test_gate.py" in command))

    def test_support_failure_reports_failure_after_other_independent_checks(self):
        calls = []
        def fail_adapter(label, args, **kwargs):
            calls.append(args)
            if "harbor==0.21.0" in args:
                raise subprocess.CalledProcessError(1, args)
            return json.dumps({"services": {"document-processor": {}, "workspace-general": {},
                "runtime": {"depends_on": {"workspace-general": {"condition": "service_completed_successfully"}}},
                "material-worker": {"depends_on": {"document-processor": {"condition": "service_completed_successfully"}}}}})
        with patch.object(ci, "run", fail_adapter):
            with self.assertRaisesRegex(RuntimeError, "Workspace Harbor adapter regressions"):
                ci.main(stage="Support")
        self.assertTrue(any("scripts/workspace/python_test_gate.py" in command for command in calls))
        self.assertFalse(any("scripts/workspace/runtime_outbox_gate.py" in command for command in calls))

    def test_compose_structure_chooses_isolated_capacity_inputs_without_changing_host_environment(self):
        host_environment = {key: value for key, value in os.environ.items()
                            if not key.startswith("UPLOAD_") and key not in (
                                "WORK_RETURN_AUDIT_INTERVAL_SECONDS", "ENVIRONMENT_EXECUTION_HELPER")}
        with patch.dict(os.environ, host_environment, clear=True), \
                patch.object(ci.subprocess, "check_output", return_value="f" * 40), \
                patch.object(ci.subprocess, "run") as command:
            ci.run("Compose structure", ["docker", "compose", "--env-file", ".env.example", "config"])
            environment = command.call_args.kwargs["env"]
            self.assertEqual(environment["UPLOAD_BODY_MAX_BYTES"], "1048576")
            self.assertEqual(environment["UPLOAD_TEMP_MAX_BYTES"], "4194304")
            self.assertEqual(environment["UPLOAD_MAX_CONCURRENT"], "2")
            self.assertEqual(environment["WORK_RETURN_AUDIT_INTERVAL_SECONDS"], "3600")
            self.assertEqual(environment["ENVIRONMENT_EXECUTION_HELPER"], "/opt/centaeris/host/execution_agent")
            self.assertEqual(dict(os.environ), host_environment)
            self.assertNotIn("UPLOAD_BODY_MAX_BYTES", os.environ)

    def test_web_prepares_rust_and_core_before_parallel_tests(self):
        for stage in ("Web", "All"):
            with self.subTest(stage=stage):
                calls = []
                def record(label, args, **kwargs):
                    calls.append(args)
                    return json.dumps({"services": {"document-processor": {}, "workspace-general": {},
                        "runtime": {"depends_on": {"workspace-general": {"condition": "service_completed_successfully"}}},
                        "material-worker": {"depends_on": {"document-processor": {"condition": "service_completed_successfully"}}}}})
                with patch.object(ci, "run", record):
                    ci.main(stage=stage)
                toolchain = calls.index(["rustup", "show", "active-toolchain"])
                source = calls.index(["node", "scripts/workspace/core-source.mjs"])
                tests = next(i for i, command in enumerate(calls) if "test:unit" in command)
                self.assertLess(toolchain, source)
                self.assertLess(source, tests)
        with patch.object(ci, "run", side_effect=RuntimeError("preparation failed")) as run:
            with self.assertRaises(RuntimeError):
                ci.main(stage="Web")
        self.assertFalse(any("test:unit" in call.args[1] for call in run.call_args_list))

    def test_loading_the_gate_preserves_the_hosted_test_discovery_path(self):
        self.assertEqual(sys.path, original_search_path)

    def test_backend_matrix_partitions_every_backend_check_exactly_once(self):
        selected = {}
        enabled = {"condition": "service_completed_successfully"}
        config = {"services": {"document-processor": {}, "workspace-general": {},
                  "runtime": {"depends_on": {"workspace-general": enabled}},
                  "material-worker": {"depends_on": {"document-processor": enabled}}}}
        for stage in ci.STAGES:
            calls = []
            with patch.object(ci, "run", side_effect=lambda label, args, **kw: calls.append(label) or json.dumps(config)):
                ci.main(True, stage)
            selected[stage] = set(calls)
        backend = set().union(*(selected[stage] for stage in ci.BACKEND_STAGES))
        self.assertEqual(backend, selected["All"] - selected["Rust"] - selected["Web"])
        self.assertEqual(sum(len(selected[stage]) for stage in ci.BACKEND_STAGES), len(backend))

    def test_api_matrix_splits_django_and_runs_the_mcp_gate_once(self):
        for part in (None, "regular", "migrations"):
            with self.subTest(part=part), patch.object(ci, "run") as run:
                ci.main(stage="ApiPostgres", api_part=part)
                calls = [call.args[1] for call in run.call_args_list]
                django = [cmd[cmd.index("scripts/workspace/python_test_gate.py") + 1:]
                          for cmd in calls if "scripts/workspace/python_test_gate.py" in cmd]
                self.assertEqual(django, [["api", "--api-part", part]] if part else [["api"]])
                self.assertEqual(sum("scripts/workspace/platform-mcp-client-gate.py" in cmd for cmd in calls),
                                 int(part != "migrations"))
        with self.assertRaises(ValueError):
            ci.main(stage="All", api_part="regular")

    def test_web_checks_shared_types_and_component_interactions(self):
        config = {"services": {"document-processor": {}, "workspace-general": {},
            "runtime": {"depends_on": {"workspace-general": {"condition": "service_completed_successfully"}}},
            "material-worker": {"depends_on": {"document-processor": {"condition": "service_completed_successfully"}}}}}
        for skip in (False, True):
            calls = []
            with patch.object(ci, "run", side_effect=lambda label, args, **kw: calls.append(args) or json.dumps(config)):
                ci.main(skip, stage="Web")
            self.assertTrue(any("@centaeris/agent-worker" in command and "test" in command for command in calls))
            self.assertTrue(any("@centaeris/ui" in command and "typecheck" in command for command in calls))
            self.assertEqual(any("test:components" in command for command in calls), not skip)

    def test_gate_preserves_backend_checks_and_frontend_skip_scope(self):
        for skip in (False, True):
            calls = []
            config = {"services": {"document-processor": {}, "workspace-general": {},
                      "runtime": {"depends_on": {"workspace-general": {"condition": "service_completed_successfully"}}},
                      "material-worker": {"depends_on": {"document-processor": {"condition": "service_completed_successfully"}}}}}
            def record(label, args, **kwargs):
                calls.append(args)
                return json.dumps(config)
            with patch.object(ci, "run", record):
                ci.main(skip)
            self.assertTrue(any("build" in c and "web" in c for c in calls))
            self.assertEqual(any("test:unit" in c for c in calls), not skip)
            for script in ("scripts/workspace/runtime_outbox_gate.py", "scripts/workspace/agent-run-authorization-gate.py",
                           "scripts/workspace/transcript-schema.py", "scripts/workspace/test_transcript_schema.py",
                           "scripts/workspace/platform-mcp-client-gate.py", "scripts/workspace/retained_acceptance"):
                self.assertTrue(any(script in c for c in calls), script)
            self.assertTrue(any("scripts/workspace/python_test_gate.py" in c and "api" == c[-1] for c in calls))

    def test_failure_stops_the_gate(self):
        with patch.object(ci, "run", side_effect=RuntimeError("failed")) as run:
            with self.assertRaises(RuntimeError):
                ci.main()
            self.assertEqual(run.call_count, 1)
        with self.assertRaises(subprocess.CalledProcessError):
            ci.run("synthetic failed command", [sys.executable, "-c", "raise SystemExit(7)"])


if __name__ == "__main__":
    unittest.main()
