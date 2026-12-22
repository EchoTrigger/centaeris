from django.db import connection
from django.test import TransactionTestCase

from .models import AgentRun, SessionEvent
from .test_hosted_operations import OperationFixture
from .testing import leased_model_execution_fixture, leased_subagent_job_fixture


class ChildTakeoverTests(OperationFixture, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        run = self.record = AgentRun.objects.get(pk=self.post().json()["agentRunId"])
        self.owner = leased_model_execution_fixture(self, run)
        leased_subagent_job_fixture(run)
        SessionEvent.objects.create(
            eventId="completed", workspace=self.workspace, session=run.session, agent_run=run,
            sequence=11, agent_run_sequence=11, projects_to_agent_run_stream=False,
            createdAtMs=1, payload={"type": "agent_run_completed", "createdAtMs": 1, "payload": {"doneReason": "finalized"}},
        )
        AgentRun.objects.filter(pk=run.pk).update(status="completed")
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE runtime.runtime_events ADD COLUMN IF NOT EXISTS session_id text, "
                           "ADD COLUMN IF NOT EXISTS task_id text, ADD COLUMN IF NOT EXISTS visibility text, "
                           "ADD COLUMN IF NOT EXISTS at_ms bigint, ADD COLUMN IF NOT EXISTS payload_json text")
            cursor.execute("UPDATE runtime.runtime_jobs SET lease_owner='replacement-controller' "
                           "WHERE job_kind='agent_run.lifecycle'")
        self.body = {
            "schema": "runtime.agent_run_lifecycle.resolve.v1", "jobId": f"agent_run.lifecycle:{run.pk}",
            "agentRunId": run.pk, "authorizationDigest": run.authorization.digest,
            "leaseOwner": "replacement-controller", "executionMode": "retained",
        }

    def resolve(self, **values):
        from django.conf import settings
        return self.client.post("/internal/agent-run-lifecycle/resolve", self.body | values,
                                content_type="application/json", HTTP_X_INTERNAL_TOKEN=settings.INTERNAL_API_TOKEN)

    def test_takeover_preserves_children_until_last_terminal(self):
        response = self.resolve()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["disposition"], "draining")
        self.record.refresh_from_db()
        self.assertEqual(self.record.status, "completed")
        self.assertEqual(self.record.environment.controller_purpose, "execute")
        self.assertEqual(self.record.environment.controller_lease_owner, "replacement-controller")
        self.assertEqual(self.resolve(leaseOwner=self.owner).status_code, 409)
        with connection.cursor() as cursor:
            cursor.execute("UPDATE runtime.runtime_jobs SET status='succeeded' WHERE job_kind='subagent.run'")
        self.assertEqual(self.resolve().json()["disposition"], "terminal")

    def test_cancelled_parent_never_resumes_children(self):
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO runtime.runtime_events(event_id,event_type) VALUES (%s,%s)",
                           [f"agent_run_cancel_requested:{self.record.pk}", "runtime.agent_run.cancel_requested.v1"])
        self.assertEqual(self.resolve().json()["disposition"], "terminal")

    def test_unrelated_child_does_not_delay_cleanup(self):
        with connection.cursor() as cursor:
            cursor.execute("UPDATE runtime.subagent_job_bindings SET parent_agent_run_id='other'")
        self.assertEqual(self.resolve().json()["disposition"], "terminal")

    def test_cleanup_lease_never_acquires_execution_authority(self):
        with connection.cursor() as cursor:
            cursor.execute("UPDATE runtime.runtime_jobs SET lease_purpose='control' WHERE job_kind='agent_run.lifecycle'")
        self.assertEqual(self.resolve().json()["disposition"], "terminal")

    def test_revoked_membership_retains_only_cleanup_authority(self):
        from .models import WorkspaceMembership
        WorkspaceMembership.objects.filter(pk=self.record.membership_ref).delete()
        self.assertEqual(self.resolve().json()["disposition"], "terminal")
