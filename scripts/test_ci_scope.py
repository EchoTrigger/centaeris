"""Protect affected-product routing and the mandatory aggregate result."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import ci_scope
from ci_scope import select_products, aggregate_result, PRODUCTS, JOBS


class EventScopeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.event = self.root / "event.json"
        self.enterContext(patch.object(ci_scope, "ROOT", self.root))
        self.git("init", "-q")
        self.trunk = self.commit("README.md")
        self.parent = self.commit("packages/workspace/api/app_core/test_example.py")
        self.top = self.commit("packages/workspace/web/src/example.ts")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.name=CI", "-c", "user.email=ci@example.org",
             "-c", "commit.gpgsign=false", *args], cwd=self.root, text=True,
        ).strip()

    def commit(self, path):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(path, encoding="utf-8")
        self.git("add", path)
        self.git("commit", "-qm", path)
        return self.git("rev-parse", "HEAD")

    def selected(self, name, **event):
        self.event.write_text(json.dumps(event), encoding="utf-8")
        with patch.object(os, "environ", {"GITHUB_EVENT_NAME": name, "GITHUB_EVENT_PATH": str(self.event)}):
            paths = ci_scope.changed_paths()
        if paths is None:
            return set(PRODUCTS)
        return {key for key, value in select_products(paths).items() if value}

    def test_stack_includes_parent_and_current_products(self):
        pr = {"base": {"ref": "feat/api", "sha": self.parent},
              "stack": {"base": {"ref": "main", "sha": self.trunk}}}
        self.assertEqual(self.selected("pull_request", pull_request=pr),
                         {"workspacePython", "web", "docker"})

    def test_updated_parent_expands_checks_after_replaying_child(self):
        self.git("checkout", "-q", "--detach", self.parent)
        updated = self.commit("packages/sdk/index.ts")
        self.git("cherry-pick", self.top)
        pr = {"base": {"ref": "feat/api", "sha": updated},
              "stack": {"base": {"ref": "main", "sha": self.trunk}}}
        self.assertEqual(self.selected("pull_request", pull_request=pr),
                         {"workspacePython", "web", "docker", "localNode"})

    def test_stack_routes_both_paths_when_a_file_moves_between_products(self):
        base = self.commit("packages/sdk/index.ts")
        parent = self.commit("docs/example.md")
        self.git("mv", "packages/sdk/index.ts", "packages/workspace/web/src/moved.ts")
        self.git("commit", "-qm", "Move SDK code to the web app")
        pr = {"base": {"ref": "feat/docs", "sha": parent},
              "stack": {"base": {"ref": "main", "sha": base}}}
        self.assertEqual(self.selected("pull_request", pull_request=pr),
                         {"localNode", "web", "docker"})

    def test_missing_stack_base_never_narrows_to_parent(self):
        for stack in ({}, {"base": None}, {"base": {}}, {"base": {"sha": "0" * 40}}):
            with self.subTest(stack=stack):
                pr = {"base": {"ref": "feat/api", "sha": self.parent}, "stack": stack}
                self.assertEqual(self.selected("pull_request", pull_request=pr), set(PRODUCTS))

    def test_incomplete_pr_events_run_all_products(self):
        for event in ({}, {"pull_request": {}}, {"pull_request": {"base": {"ref": "main"}}}):
            with self.subTest(event=event):
                self.assertEqual(self.selected("pull_request", **event), set(PRODUCTS))

    def test_unlinked_child_runs_all_products(self):
        pr = {"base": {"ref": "feat/api", "sha": self.parent}}
        self.assertEqual(self.selected("pull_request", pull_request=pr), set(PRODUCTS))

    def test_main_pr_and_push_use_their_own_base(self):
        pr = {"base": {"ref": "main", "sha": self.parent}, "stack": None}
        self.assertEqual(self.selected("pull_request", pull_request=pr), {"web", "docker"})
        self.assertEqual(self.selected("push", before=self.parent), {"web", "docker"})
        self.assertEqual(self.selected("workflow_dispatch"), set(PRODUCTS))


class ScopeTests(unittest.TestCase):
    def test_workspace_harbor_inputs_run_python_and_preserve_local_coverage(self):
        for path in (
                "scripts/harbor/workspace_plan.py", "scripts/harbor/workspace_benchmark.py",
                "scripts/harbor/test_workspace_plan.py", "scripts/harbor/workspace-pilot-tasks.json",
                "scripts/harbor/workspace_monitor/app.js", "scripts/harbor/workspace_monitor.compose.yml",
                "scripts/harbor/workspace-benchmark.md", "scripts/harbor/workspace-monitor.md",
                "scripts/harbor/benchmark-transport.json", "scripts/harbor/full-tasks.json",
                "scripts\\harbor\\test_workspace_provisioner.py"):
            with self.subTest(path=path):
                selected = select_products([path])
                self.assertEqual({key for key, value in selected.items() if value},
                                 {"coreRust", "localNode", "workspacePython"})

    def test_legacy_harbor_runner_keeps_its_existing_product_selection(self):
        for path in ("scripts/harbor/runner.py", "scripts/harbor/test_runner.py", "scripts/harbor/run.ps1"):
            with self.subTest(path=path):
                selected = select_products([path])
                self.assertEqual({key for key, value in selected.items() if value}, {"coreRust", "localNode"})

    def test_shared_core_locks_and_unknown_inputs_expand_to_all_products(self):
        for path in ("packages/core/src/lib.rs", "Cargo.lock", "pnpm-lock.yaml", "pnpm-workspace.yaml", "uv.lock", "new-build-input"):
            self.assertTrue(all(select_products([path]).values()), path)

    def test_web_only_changes_keep_local_and_core_gates_out_of_scope(self):
        result = select_products(["packages/workspace/web/src/routes/App.jsx"])
        self.assertTrue(result["web"] and result["docker"])
        self.assertFalse(result["coreRust"] or result["localNode"] or result["workspaceRust"])

    def test_shared_model_packages_check_both_rust_consumers_and_hosted_integration(self):
        for package in ("model-http", "model-gateway", "model-client"):
            with self.subTest(package=package):
                selected = select_products([f"packages/{package}/src/lib.rs"])
                self.assertEqual({key for key, value in selected.items() if value},
                                 {"coreRust", "workspaceRust", "workspacePython", "docker"})

    def test_api_test_only_changes_use_the_python_gate(self):
        for path in ("packages/workspace/api/app_core/test_native_model_grant.py", "packages/workspace/api/app_core/tests.py"):
            selected = select_products([path])
            self.assertEqual({key for key, value in selected.items() if value}, {"workspacePython"})

    def test_api_and_cli_changes_include_their_contract_consumers(self):
        api = select_products(["packages/workspace/api/app_core/http/messages.py"])
        self.assertTrue(api["workspacePython"] and api["workspaceRust"] and api["docker"])
        ui = select_products(["packages/electron-shell/windowShell.mjs"])
        self.assertEqual({key for key, value in ui.items() if value}, set())
        services = select_products(["packages/cli/runtime/src/schedules.rs"])
        self.assertEqual({key for key, value in services.items() if value}, {"coreRust", "localNode"})

    def test_visualization_changes_check_both_consumers_and_web_image(self):
        selected = select_products(["packages/visuals/src/Renderer.tsx"])
        self.assertEqual({key for key, value in selected.items() if value},
                         {"localNode", "web", "docker"})

    def test_inline_visualization_skill_changes_check_local_gates_and_docker(self):
        for path in ("system-skills/inline-visualizations/SKILL.md",
                     "system-skills/inline-visualizations/references/catalog.md"):
            with self.subTest(path=path):
                selected = select_products([path])
                self.assertEqual({key for key, value in selected.items() if value},
                                 {"coreRust", "localNode", "docker"})

    def test_shared_ui_checks_both_consumers_and_web_image(self):
        for path in ("packages/ui/src/theme-store.ts",
                     "packages/ui/src/components/dialog.tsx"):
            selected = select_products([path])
            self.assertEqual({key for key, value in selected.items() if value},
                             {"localNode", "web", "docker"})

    def test_documentation_can_return_a_result_without_product_builds(self):
        self.assertFalse(any(select_products(["docs/workspace/Product.md"]).values()))

    def test_protocol_documentation_runs_its_rust_contract_checks(self):
        for path in ("docs/reference/RuntimeProtocol.md", "docs/reference/SessionEvents.md"):
            with self.subTest(path=path):
                selected = select_products([path])
                self.assertTrue(selected["coreRust"])
                self.assertEqual({key for key, value in selected.items() if value}, {"coreRust"})
                needs = {"scope": {"result": "success", "outputs": {
                    key: str(value).lower() for key, value in selected.items()}}}
                needs.update({job: {"result": "skipped"} for job in JOBS.values()})
                needs["rust-format"] = {"result": "success"}
                self.assertFalse(aggregate_result(needs))
                needs["core-rust"]["result"] = "success"
                self.assertTrue(aggregate_result(needs))

    def test_selected_skipped_failed_cancelled_and_missing_jobs_fail_the_aggregate(self):
        selected = dict.fromkeys(PRODUCTS, False)
        selected["web"] = True
        needs = {"scope": {"result": "success", "outputs": {key: str(value).lower() for key, value in selected.items()}}}
        needs.update({job: {"result": "success" if selected[product] else "skipped"} for product, job in JOBS.items()})
        needs["rust-format"] = {"result": "skipped"}
        self.assertTrue(aggregate_result(needs))
        for result in ("skipped", "failure", "cancelled"):
            altered = {**needs, "web": {"result": result}}
            self.assertFalse(aggregate_result(altered))
        self.assertFalse(aggregate_result({key: value for key, value in needs.items() if key != "web"}))
        self.assertFalse(aggregate_result({**needs, "scope": {"result": "failure"}}))

    def test_python_requires_both_api_jobs_to_agree_on_the_test_plan(self):
        selected = dict.fromkeys(PRODUCTS, "false")
        selected["workspacePython"] = "true"
        needs = {"scope": {"result": "success", "outputs": selected}}
        needs.update({job: {"result": "skipped"} for job in JOBS.values()})
        needs["rust-format"] = {"result": "skipped"}
        job = needs["workspace-python"] = {"result": "success"}
        self.assertFalse(aggregate_result(needs))
        job["outputs"] = {"regular": "a" * 64}
        self.assertFalse(aggregate_result(needs))
        job["outputs"]["migrations"] = "b" * 64
        self.assertFalse(aggregate_result(needs))
        job["outputs"]["migrations"] = job["outputs"]["regular"]
        self.assertTrue(aggregate_result(needs))

    def test_rust_format_is_required_when_either_rust_product_is_selected(self):
        for product in ("coreRust", "workspaceRust"):
            with self.subTest(product=product):
                selected = dict.fromkeys(PRODUCTS, "false")
                selected[product] = "true"
                needs = {"scope": {"result": "success", "outputs": selected}}
                needs.update({job: {"result": "success" if key == product else "skipped"}
                              for key, job in JOBS.items()})
                self.assertFalse(aggregate_result(needs))
                for result in ("skipped", "failure", "cancelled"):
                    self.assertFalse(aggregate_result({**needs, "rust-format": {"result": result}}))
                self.assertTrue(aggregate_result({**needs, "rust-format": {"result": "success"}}))


if __name__ == "__main__":
    unittest.main()
