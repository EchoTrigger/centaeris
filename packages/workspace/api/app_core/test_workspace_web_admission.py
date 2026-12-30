"""The worker path accepts Web commands before any Runtime is available."""
from unittest.mock import patch

from django.test import TestCase, override_settings

from .models import AgentRun, AgentRunEnvironmentRelease, HostedOperationReceipt, SessionEvent
from .test_hosted_operations import OperationFixture
from .workspace_run_lease import claim_workspace_run


@override_settings(WORKSPACE_EXECUTOR="worker", RUNTIME_URL="http://127.0.0.1:1")
class WorkspaceWebAdmissionTests(OperationFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.profile.side_effect = AssertionError("unexpected execution profile lookup")
        self.schedule.side_effect = AssertionError("unexpected legacy schedule")

    def cancel(self, receipt):
        return self.client.post(
            f"/api/sessions/{receipt['sessionId']}/agent-runs/{receipt['agentRunId']}/cancel"
        )

    @patch("app_core.session_titles.enqueue_session_title")
    @patch("app_core.http.workspaces.request_agent_run_cancellation")
    def test_retry_claim_cancel_and_submit_again_without_compute(self, runtime_cancel, title):
        response = self.post()
        self.assertEqual(response.status_code, 202, response.content)
        first = response.json()
        self.assertEqual(self.post().json(), first)
        self.assertEqual(self.query().json(), first)
        self.assertEqual(self.post(text="different").status_code, 409)
        self.assertEqual(HostedOperationReceipt.objects.count(), 1)
        lease = claim_workspace_run()
        self.assertIsNotNone(lease)
        self.assertEqual(lease.run_id, first["agentRunId"])
        self.assertIsNone(claim_workspace_run())
        path = f"{self.create_url}/{first['sessionId']}/messages"
        self.assertEqual(self.post(path, operationId="second").status_code, 409)
        for _ in range(2):
            cancelled = self.cancel(first)
            self.assertEqual(cancelled.status_code, 200, cancelled.content)
            self.assertEqual(cancelled.json(), {
                "agentRunId": lease.run_id, "status": "cancelled", "disposition": "terminal",
            })
        self.assertEqual(self.post().json(), first)
        second = self.post(path, operationId="second")
        self.assertEqual(second.status_code, 202, second.content)
        self.assertEqual(second.json()["sessionId"], first["sessionId"])
        self.assertNotEqual(second.json()["agentRunId"], lease.run_id)
        self.assertEqual(claim_workspace_run().run_id, second.json()["agentRunId"])
        self.assertEqual(AgentRun.objects.count(), 2)
        self.profile.assert_not_called()
        self.schedule.assert_not_called()
        runtime_cancel.assert_not_called()
        title.assert_not_called()

    def test_old_reconciler_and_transitions_cannot_take_ownership(self):
        run_id = self.post().json()["agentRunId"]
        with patch("app_core.http.internal.get_runtime_job") as get_job:
            result = self.client.post(
                "/internal/agent-run-lifecycle/reconcile",
                {"schema": "runtime.agent_run_lifecycle.reconcile.v1", "limit": 100},
                content_type="application/json", HTTP_X_INTERNAL_TOKEN="test-internal-token",
            )
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()["scheduled"], 0)
        get_job.assert_not_called()
        run = AgentRun.objects.get(pk=run_id)
        with patch("app_core.http.internal.get_environment_release_receipt") as get_release:
            resolved = self.client.post(
                "/internal/agent-run-lifecycle/resolve",
                {"schema": "runtime.agent_run_lifecycle.resolve.v1", "agentRunId": run_id,
                 "jobId": f"agent_run.lifecycle:{run_id}", "leaseOwner": "legacy-worker",
                 "executionMode": "perRun", "authorizationDigest": run.authorization.digest},
                content_type="application/json", HTTP_X_INTERNAL_TOKEN="test-internal-token",
            )
        self.assertEqual(resolved.status_code, 409, resolved.content)
        self.assertEqual(resolved.json(), {"error": "agent_run_lifecycle_binding_mismatch"})
        get_release.assert_not_called()
        transition = self.client.post(
            "/internal/agent-runs/transition",
            {"schema": "runtime.agent_run.transition.v1", "agentRunId": run_id,
             "state": "running", "transitionReason": "legacy_transition"},
            content_type="application/json", HTTP_X_INTERNAL_TOKEN="test-internal-token",
        )
        self.assertEqual(transition.status_code, 409, transition.content)
        self.assertEqual(AgentRun.objects.get(pk=run_id).status, "queued")
        self.assertEqual(claim_workspace_run().run_id, run_id)

    def test_worker_refuses_to_mix_old_history_or_apply_an_unsupported_rewrite(self):
        with override_settings(WORKSPACE_EXECUTOR="runtime"):
            self.profile.side_effect = None
            self.schedule.side_effect = None
            accepted = self.post().json()
        run = AgentRun.objects.get(pk=accepted["agentRunId"])
        AgentRun.objects.filter(pk=run.pk).update(status="completed")
        AgentRunEnvironmentRelease.objects.create(
            agent_run=run, environment=run.environment, controller_epoch=1,
            controller_lease_digest="sha256:" + "0" * 64, authorization_digest=run.authorization.digest,
        )
        SessionEvent.objects.create(
            eventId="original", workspace=self.workspace, session=run.session, agent_run=run,
            sequence=1, agent_run_sequence=1, projects_to_agent_run_stream=True, createdAtMs=1,
            payload={"type": "user_message", "payload": {"text": "old"}},
        )
        self.assertEqual(self.post().json(), accepted)
        old = self.post(f"{self.create_url}/{run.session_id}/messages", operationId="mixed")
        self.assertEqual(old.status_code, 409)
        self.assertEqual(old.json(), {"error": "chat_history_unsupported"})
        fresh = self.create().json()["sessionId"]
        rewrite = self.post(f"{self.create_url}/{fresh}/messages", operationId="rewrite", tailAction={
            "type": "rewriteLastUser", "targetMessageId": "target", "expectedTailMessageId": "tail",
        })
        self.assertEqual(rewrite.status_code, 409)
        self.assertEqual(rewrite.json(), {"error": "chat_input_unsupported"})
        self.assertIsNone(claim_workspace_run())
        self.assertEqual(AgentRun.objects.count(), 1)

    def test_legacy_pending_files_block_next_turn(self):
        with override_settings(WORKSPACE_EXECUTOR="runtime"):
            self.profile.side_effect = None
            self.schedule.side_effect = None
            receipt = self.post().json()
        run = AgentRun.objects.get(pk=receipt["agentRunId"])
        self.assertEqual(run.allocation_state, "legacy")
        AgentRun.objects.filter(pk=run.id).update(status="completed")
        blocked = self.post(f"{self.create_url}/{run.session_id}/messages", operationId="again")
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json()["error"], "session_workspace_preservation_pending")
        self.assertIsNone(claim_workspace_run())
