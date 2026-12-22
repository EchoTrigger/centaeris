from concurrent.futures import ThreadPoolExecutor
import time

from django.conf import settings
from django.db import connection, transaction
from django.test import Client, TransactionTestCase

from .models import AgentRun, Session, SessionEvent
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
        return self.client.post("/internal/agent-run-lifecycle/resolve", self.body | values,
                                content_type="application/json", HTTP_X_INTERNAL_TOKEN=settings.INTERNAL_API_TOKEN)

    def test_terminal_projection_waits_for_session_without_blocking_child_run_checks(self):
        from .session_event import project_committed_agent_run

        def project(via_http):
            try:
                if not via_http:
                    return project_committed_agent_run(self.record, "completed").status
                response = Client().post("/internal/agent-runs/transition", {
                    "schema": "runtime.agent_run.transition.v1", "agentRunId": self.record.pk,
                    "state": "completed", "transitionReason": "runtime_session_terminal_committed",
                }, content_type="application/json", HTTP_X_INTERNAL_TOKEN=settings.INTERNAL_API_TOKEN)
                self.assertEqual(response.status_code, 200, response.content)
                return response.json()["state"]
            finally:
                connection.close()

        for via_http in (True, False):
            with self.subTest(via_http=via_http), ThreadPoolExecutor(max_workers=1) as pool:
                AgentRun.objects.filter(pk=self.record.pk).update(status="running")
                Session.objects.filter(pk=self.record.session_id).update(latestAttentionSequence=0)
                with transaction.atomic(), connection.cursor() as cursor:
                    # Hold the same first pin as a child query, then allow the
                    # terminal writer to contend before taking the Run pin.
                    cursor.execute("SELECT id FROM app_core_session WHERE id=%s FOR SHARE", [self.record.session_id])
                    writer = pool.submit(project, via_http)
                    deadline = time.monotonic() + 5
                    while True:
                        cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted "
                                       "AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))")
                        if cursor.fetchone()[0]:
                            break
                        if writer.done():
                            self.fail(f"projection did not wait for the Session: {writer.result()}")
                        self.assertLess(time.monotonic(), deadline, "projection never waited on the child")
                        time.sleep(.01)
                    cursor.execute("SELECT id FROM app_core_agentrun WHERE id=%s FOR SHARE NOWAIT", [self.record.pk])
                    self.assertEqual(cursor.fetchone()[0], self.record.pk)
                self.assertEqual(writer.result(timeout=5), "completed")
                self.record.refresh_from_db()
                self.assertEqual(self.record.session.latestAttentionSequence, 11)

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
