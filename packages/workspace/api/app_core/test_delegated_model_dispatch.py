"""The authenticated model relay may outlive a parent only for a leased child."""
import json
from unittest.mock import patch

from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings
from django.db import connection
from django.test import TransactionTestCase

from .http import internal_model
from .model_adapter.common import zero_usage
from .models import AgentRun, ModelRunLog, Session, SessionEvent, WorkspaceMembership
from .test_hosted_operations import OperationFixture
from .testing import leased_model_execution_fixture, leased_subagent_job_fixture
from .tests import prepared_prompt_for_test


async def drain(response):
    return b"".join([frame async for frame in response.streaming_content])


class DelegatedModelDispatchTests(OperationFixture, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        response = self.post()
        self.assertEqual(response.status_code, 202, response.content)
        run = self.run_record = AgentRun.objects.get(pk=response.json()["agentRunId"])
        leased_model_execution_fixture(self, run)
        self.body = {
            "schema": "api.model.run.v1", "agentRunId": run.pk,
            "modelConfigRef": run.modelConfig_id, "authorizationRef": run.authorization.pk,
            "authorizationDigest": run.authorization.digest, "maxOutputTokens": self.model.maxOutputTokens,
            "preparedPrompt": prepared_prompt_for_test(self.model),
        }
        self.child = self.body | leased_subagent_job_fixture(run)

    def send(self, body, accept="application/json"):
        return self.client.post(
            "/internal/model-runs", json.dumps(body), content_type="application/json",
            HTTP_X_INTERNAL_TOKEN=settings.INTERNAL_API_TOKEN, HTTP_ACCEPT=accept,
        )

    def terminal(self, kind="agent_run_completed"):
        run = self.run_record
        SessionEvent.objects.create(
            eventId=kind, workspace=self.workspace, session=run.session, agent_run=run,
            sequence=11, agent_run_sequence=11, projects_to_agent_run_stream=False,
            createdAtMs=1, payload={"type": kind},
        )

    def test_completed_parent_cannot_dispatch_but_current_child_can(self):
        self.terminal()
        # Core can commit before the Run projection catches up.
        self.assertEqual(self.send(self.body).status_code, 409)
        AgentRun.objects.filter(pk=self.run_record.pk).update(status="completed")
        with patch("app_core.model_adapter.fake_model_response", return_value={"text": "done", "usage": zero_usage()}) as provider:
            response = self.send(self.child)
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()["text"], "done")
            self.assertNotIn("subagentLeaseOwner", provider.call_args.args[1])
            provider.assert_called_once()
        receipt = ModelRunLog.objects.get(agentRunId=self.run_record.pk)
        self.assertEqual((receipt.userId, receipt.workspaceId), (self.user.pk, self.workspace.pk))
        self.assertEqual(self.send(self.body).status_code, 409)

    def test_child_binding_is_required_without_selected_materials(self):
        with patch("app_core.model_adapter.fake_model_response") as provider:
            self.assertEqual(self.send(self.body | {"subagentJobId": "unknown"}).status_code, 400)
            self.assertEqual(self.send(self.body | {"subagentLeaseOwner": "orphan"}).status_code, 400)
            self.assertEqual(self.send(self.child | {"subagentJobId": "job\x00"}).status_code, 400)
            self.assertEqual(self.send(self.child | {"subagentJobId": "unknown"}).status_code, 409)
            self.assertEqual(self.send(self.child | {"sessionId": "forged"}).status_code, 400)
            self.assertEqual(self.send(self.child | {"subagentLeaseOwner": "stale-child-execution-owner"}).status_code, 409)
            with connection.cursor() as cursor:
                cursor.execute("UPDATE runtime.subagent_job_bindings SET child_session_id='other'")
            self.assertEqual(self.send(self.child).status_code, 409)
            provider.assert_not_called()

    def test_expired_child_and_cancelled_parent_do_not_dispatch(self):
        with connection.cursor() as cursor:
            cursor.execute("UPDATE runtime.runtime_jobs SET lease_expires_at_ms=0 WHERE job_kind='subagent.run'")
        self.assertEqual(self.send(self.child).status_code, 409)
        with connection.cursor() as cursor:
            cursor.execute("UPDATE runtime.runtime_jobs SET lease_expires_at_ms=9223372036854775807")
            cursor.execute("INSERT INTO runtime.runtime_events VALUES (%s, 'runtime.agent_run.cancel_requested.v1')",
                           ["agent_run_cancel_requested:" + self.run_record.pk])
        self.assertEqual(self.send(self.child).status_code, 409)

    def test_interrupt_or_child_cancellation_stops_dispatch(self):
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO runtime.runtime_events VALUES (%s, 'subagent.cancel_requested.v1')",
                           ["subagent_cancel_requested:" + self.child["subagentJobId"]])
        self.assertEqual(self.send(self.child).status_code, 409)
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM runtime.runtime_events")
        self.terminal("agent_run_interrupted")
        self.assertEqual(self.send(self.child).status_code, 409)

    def test_failed_and_unconfirmed_completion_both_deny_children(self):
        AgentRun.objects.filter(pk=self.run_record.pk).update(status="completed")
        self.assertEqual(self.send(self.child).status_code, 409)
        self.terminal("agent_run_failed")
        self.assertEqual(self.send(self.child).status_code, 409)

    def test_membership_revocation_between_admission_and_dispatch_blocks_the_provider(self):
        validate = internal_model._validate_model_run

        async def admit_then_revoke(payload):
            model = await validate(payload)
            self.assertEqual(model, self.run_record.modelConfig_id)
            await WorkspaceMembership.objects.filter(pk=self.run_record.membership_ref).adelete()
            return model

        with (
            patch.object(internal_model, "_validate_model_run", admit_then_revoke),
            patch("app_core.model_adapter.fake_model_response") as provider,
        ):
            response = self.send(self.child)
            self.assertEqual(response.status_code, 502, response.content)
            self.assertEqual(response.json()["reasonType"], "model_dispatch_authority_denied")
            provider.assert_not_called()

    def test_suspension_after_admission_blocks_child_even_after_reinstatement(self):
        validate = internal_model._validate_model_run
        run = self.run_record
        membership = WorkspaceMembership.all_objects.filter(pk=run.membership_ref)

        async def admit_then_suspend(payload):
            model = await validate(payload)
            self.assertEqual(model, run.modelConfig_id)
            await membership.aupdate(suspended_at=run.createdAt, revoked_at=run.createdAt)
            return model

        with patch("app_core.model_adapter.fake_model_response") as provider:
            with patch.object(internal_model, "_validate_model_run", admit_then_suspend):
                response = self.send(self.child)
            self.assertEqual(response.status_code, 502, response.content)
            self.assertEqual(response.json()["reasonType"], "model_dispatch_authority_denied")
            membership.update(suspended_at=None)
            for payload in (self.child, self.body):
                response = self.send(payload)
                self.assertEqual(response.status_code, 404, response.content)
                self.assertEqual(response.json(), {"error": "agent_run_authorization_not_found"})
            provider.assert_not_called()

    def test_deleted_session_after_validation_denies_dispatch_without_a_receipt(self):
        validate = internal_model._validate_model_run
        session = Session.objects.filter(pk=self.run_record.session_id)
        original_status = self.run_record.session.status

        async def admit_then_delete(payload):
            model = await validate(payload)
            self.assertEqual(model, self.run_record.modelConfig_id)
            await session.aupdate(status="deleted", deletedAt=self.run_record.createdAt)
            return model

        with (
            patch.object(internal_model, "_validate_model_run", admit_then_delete),
            patch("app_core.model_adapter.fake_model_response") as provider,
        ):
            response = self.send(self.child)
            self.assertEqual(response.status_code, 502, response.content)
            self.assertEqual(response.json()["reasonType"], "model_dispatch_authority_denied")
            session.update(status=original_status, deletedAt=None)
            stream = self.send(self.child, "text/event-stream")
            self.assertEqual(stream.status_code, 200)
            self.assertIn(b"model_dispatch_authority_denied", async_to_sync(drain)(stream))
            provider.assert_not_called()
        self.assertFalse(ModelRunLog.objects.filter(agentRunId=self.run_record.pk).exists())

    def test_revalidate_lease_before_sync_and_streaming_provider_requests(self):
        validate = internal_model._validate_model_run

        def rotate(owner):
            with connection.cursor() as cursor:
                cursor.execute("UPDATE runtime.runtime_jobs SET lease_owner=%s WHERE job_kind='subagent.run'", [owner])

        async def admit_then_rotate(payload):
            model = await validate(payload)
            self.assertEqual(model, self.run_record.modelConfig_id)
            await sync_to_async(rotate)("new-child-execution-owner")
            return model

        with (
            patch.object(internal_model, "_validate_model_run", admit_then_rotate),
            patch("app_core.model_adapter.fake_model_response") as provider,
        ):
            response = self.send(self.child)
            self.assertEqual(response.status_code, 502, response.content)
            self.assertEqual(response.json()["reasonType"], "model_dispatch_authority_denied")
            rotate(self.child["subagentLeaseOwner"])
            stream = self.send(self.child, "text/event-stream")
            self.assertEqual(stream.status_code, 200)
            self.assertIn(b"model_dispatch_authority_denied", async_to_sync(drain)(stream))
            provider.assert_not_called()
