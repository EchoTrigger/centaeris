from django.test import SimpleTestCase
from django.urls import Resolver404, resolve


class ExecutionSurfaceTests(SimpleTestCase):
    def test_retired_executors_cannot_obtain_credentials_or_publish(self):
        for endpoint in (
            "agent-run-lifecycle/resolve", "agent-run-lifecycle/control",
            "agent-run-lifecycle/finalize", "agent-runs/session-workspace/resolve",
            "agent-runs/execution-workspace/stage", "agent-runs/materials/prepare",
            "agent-runs/read-input", "agent-runs/cleanup-receipt",
            "artifacts/publish", "artifacts/status", "mcp/credential",
            "mcp-connectors/authorize", "model-runs", "model-runs/native-grant",
            "environments/x/environment-profile", "environments/x/provision-authorizations",
            "environments/x/maintenance-authorizations",
        ):
            with self.subTest(endpoint=endpoint), self.assertRaises(Resolver404):
                resolve("/internal/" + endpoint)
        with self.assertRaises(Resolver404):
            resolve("/api/jobs/old")

    def test_platform_document_capability_still_requires_authentication(self):
        response = self.client.post("/internal/materials/processor", {}, content_type="application/json")
        self.assertIn(response.status_code, (401, 403))
