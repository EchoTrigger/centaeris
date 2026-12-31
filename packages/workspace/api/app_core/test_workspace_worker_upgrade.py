"""Cut over a PostgreSQL database without starting its previous executors."""
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, transaction
from django.test import TestCase, override_settings

from .agent_run_authorization_factory import create_agent_run_authorization
from .models import AgentRun, AgentRunEnvironmentRelease
from .platform_reconciler import main
from .runtime_client import TranscriptRuntimeError
from .runtime_schema_test_helpers import isolate_runtime_schema
from .session_event import project_committed_agent_run
from .test_hosted_operations import OperationFixture
from .testing import create_session
from .transcript_content_relay import stream_transcript_content
from .workspace_chat import append_locked
from .workspace_run_lease import claim_workspace_run


# Columns used by the upgrade in the last shipped Runtime schema. Runtime
# creates these outside Django migrations, so an empty database lacks them.
_RUNTIME = """
CREATE SCHEMA runtime;
CREATE TABLE runtime.runtime_jobs(job_id text PRIMARY KEY, status text NOT NULL,
    lease_owner text, lease_expires_at_ms bigint);
CREATE TABLE runtime.runtime_turn_supplement_queues(accepting bigint, entries_json text);
CREATE TABLE runtime.resource_claims(expires_at_ms bigint);
CREATE TABLE runtime.question_waiters(checkpoint_id text);
CREATE TABLE runtime.resident_sandboxes(instance_id text);
CREATE TABLE runtime.prewarm_slots(host_id text);
CREATE TABLE runtime.environment_retirements(allocation_execution_id text, instance_id text,
    environment_id text, state text);
CREATE TABLE runtime.environment_creation_attempts(allocation_execution_id text, instance_id text, state text);
CREATE TABLE runtime.execution_instances(execution_id text, instance_id text, environment_id text);
CREATE TABLE runtime.agent_run_cleanup_receipts(agent_run_id text, instance_id text, environment_id text,
    controller_epoch bigint, authorization_digest text, cleanup_complete boolean, physical_removed boolean);
"""


def prepare():
    output = StringIO()
    call_command("prepare_workspace_worker", stdout=output)
    return output.getvalue().strip()


@override_settings(WORKSPACE_EXECUTOR="worker")
class WorkerUpgradeTests(OperationFixture, TestCase):
    def setUp(self):
        super().setUp()
        isolate_runtime_schema(self)

    def test_fresh_install_and_pending_worker_survive_retry(self):
        self.assertEqual(prepare(), "workspace_worker_ready")
        receipt = self.post().json()
        self.assertEqual(prepare(), "workspace_worker_ready")
        with connection.cursor() as cursor:
            cursor.execute("SELECT to_regnamespace('runtime')")
            self.assertIsNone(cursor.fetchone()[0])
        self.assertEqual(claim_workspace_run().run_id, receipt["agentRunId"])
        self.assertIsNone(claim_workspace_run())
        self.schedule.assert_not_called()

    @patch.dict("os.environ", {"WORKSPACE_EXECUTOR": "worker"}, clear=True)
    def test_obsolete_reconciler_does_not_start(self):
        with patch("app_core.platform_reconciler.run") as poll:
            main()
            poll.assert_not_called()

    def test_failure_does_not_retire_or_replay_pending_work(self):
        with connection.cursor() as cursor:
            cursor.execute(_RUNTIME)
            cursor.execute("INSERT INTO runtime.runtime_jobs VALUES ('old','running','previous',1)")
            cursor.execute("INSERT INTO runtime.question_waiters VALUES ('checkpoint')")
            cursor.execute("INSERT INTO runtime.runtime_turn_supplement_queues VALUES (0,'[{}]')")
            cursor.execute("INSERT INTO runtime.environment_creation_attempts VALUES ('work','vm','dispatched')")
            with self.assertRaisesRegex(CommandError, "jobs=1, questions=1, supplements=1, allocations=1"):
                prepare()
            cursor.execute("SELECT status, lease_owner FROM runtime.runtime_jobs")
            self.assertEqual(cursor.fetchone(), ("running", "previous"))
            cursor.execute("UPDATE runtime.runtime_jobs SET status='queued'")
            self.assertEqual(cursor.rowcount, 1)
        self.assertIsNone(claim_workspace_run())

    def test_sealed_history_is_preserved_and_old_claims_cannot_resume(self):
        session = create_session(workspace=self.workspace, owner=self.user)
        run = AgentRun.objects.create(workspace=self.workspace, session=session, user=self.user,
                                      modelConfig=self.model, prompt="before", status="running")
        create_agent_run_authorization(run, image_digest="sha256:" + "a" * 64)
        with connection.cursor() as cursor:
            cursor.execute(_RUNTIME)
            cursor.execute("INSERT INTO runtime.runtime_jobs VALUES ('old','succeeded',NULL,NULL)")
            with self.assertRaisesRegex(CommandError, "runs=1"):
                prepare()
            answer = "历史" * 4000
            append_locked(run,
                ("agent_run_started", {"userObjective": run.prompt}),
                ("user_message", {"messageId": "before", "text": run.prompt}),
                ("assistant_message", {"messageId": "answer", "modelMarkdown": answer, "status": "done"}),
                ("agent_run_completed", {"doneReason": "finalized"}))
            project_committed_agent_run(run, expected_status="completed")
            AgentRunEnvironmentRelease.objects.create(
                agent_run=run, environment=run.environment, controller_epoch=1,
                controller_lease_digest="sha256:" + "0" * 64, authorization_digest=run.authorization.digest,
            )
            with self.assertRaisesRegex(CommandError, "releases=1"):
                prepare()
            cursor.execute("INSERT INTO runtime.agent_run_cleanup_receipts VALUES (%s,NULL,%s,1,%s,true,false)",
                           [run.pk, run.environment_id, run.authorization.digest])
            before = list(run.events.order_by("sequence").values())
            for _ in range(2):
                self.assertEqual(prepare(), "workspace_worker_ready")
            for sql in ("INSERT INTO runtime.runtime_jobs VALUES ('new','queued',NULL,NULL)",
                        "UPDATE runtime.runtime_jobs SET status='leased', lease_owner='previous'"):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    cursor.execute(sql)
            cursor.execute("SELECT * FROM runtime.runtime_jobs")
            self.assertEqual(cursor.fetchall(), [("old", "succeeded", None, None)])
        self.assertEqual(list(run.events.order_by("sequence").values()), before)
        path = f"/api/sessions/{session.pk}/transcript"
        with patch("app_core.runtime_client._request_transcript_read", side_effect=AssertionError("old executor")):
            page = self.client.get(path).json()
            ref = page["blocks"][-1]["body"]["content"]["sourceRef"]
            content = self.client.get(path + "/content", {
                **ref, "offset": "0", "projectionGeneration": page["projectionGeneration"],
            }).json()
            self.assertEqual(content["content"], answer)
            run.events.filter(payload__type="assistant_message").delete()
            with self.assertRaisesRegex(CommandError, "history=1"):
                prepare()
            self.assertEqual(self.client.get(path).status_code, 409)

    async def test_stale_generation_never_opens_a_legacy_stream(self):
        with patch("app_core.transcript_content_relay.create_transcript_content_client") as legacy:
            with self.assertRaises(TranscriptRuntimeError):
                await anext(stream_transcript_content("session", 1, "retired", [], 1024))
            legacy.assert_not_called()
