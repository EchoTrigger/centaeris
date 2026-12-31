import importlib
import json
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.db import connection
from django.test import RequestFactory, TransactionTestCase

from .models import AgentRun, HostedOperationReceipt, WorkspaceMembership
from .test_hosted_operations import OperationFixture
from .chat_inputs import ask, pending_question
from .workspace_run_lease import claim_workspace_run


class QuestionResponseTests(OperationFixture, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        accepted = self.post().json()
        self.run = AgentRun.objects.get(pk=accepted["agentRunId"])
        ask(claim_workspace_run(self.run.pk), "choose", {"question": "Which branch?", "options": ["Release", "Main"]})
        self.run.refresh_from_db()
        self.question, _ = pending_question(self.run)
        self.url = f"/api/sessions/{self.run.session_id}/agent-runs/{self.run.pk}/questions/{self.question['questionId']}/responses"
        self.body = {"operationId": "question-response-1", "continuationId": self.question["continuationId"],
                     "action": "answer", "answer": "1\nUse Release"}

    def answers(self):
        return self.run.events.filter(payload__type="workspace_answer")

    def respond(self, **changes):
        return self.client.post(self.url, json.dumps({**self.body, **changes}), content_type="application/json")

    def test_answer_receipt_replays_after_consumption_without_creating_a_run(self):
        from .http.presentation import PresentationLoader
        from .presentation_stream import PresentationScope
        request = RequestFactory().get("/")
        request.user = self.user
        state = async_to_sync(PresentationLoader(request, PresentationScope(self.workspace.pk, self.run.session_id)).state)()
        self.assertEqual(state["question"], self.question)
        first = self.respond()
        self.assertEqual(first.status_code, 202, first.content)
        self.assertEqual(first.json(), {"operationId": "question-response-1", "command": "respondQuestion", "status": "accepted",
            "sessionId": self.run.session_id, "agentRunId": self.run.pk, "turnId": self.run.turn_id})
        AgentRun.objects.filter(pk=self.run.pk).update(status="completed")
        self.assertEqual(self.respond().json(), first.json())
        self.assertEqual(self.answers().get().payload["payload"], {
            "operationId": "question-response-1", "key": "choose", "answer": self.body["answer"],
        })
        self.assertEqual(self.respond(answer="2").status_code, 409)
        self.assertEqual(AgentRun.objects.count(), 1)
        receipt = self.client.get(f"/api/workspaces/{self.workspace.pk}/operations/respondQuestion/question-response-1")
        self.assertEqual(receipt.json(), first.json())

    def test_skip_is_explicit_and_unknown_or_incomplete_responses_fail(self):
        body = {"operationId": "skip-question", "continuationId": self.question["continuationId"], "action": "skip"}
        result = self.client.post(self.url, json.dumps(body), content_type="application/json")
        self.assertEqual(result.status_code, 202, result.content)
        self.assertEqual(self.answers().get().payload["payload"]["answer"], "User skipped this question.")
        for invalid in ({**body, "answer": None}, {**body, "action": "answer"}, {**body, "action": "aborted"},
                {**body, "unknown": True}, {**body, "operationId": ""}):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.client.post(self.url, json.dumps(invalid), content_type="application/json").status_code, 400)
        self.assertEqual(self.answers().count(), 1)

    def test_answer_and_receipt_commit_or_roll_back_together(self):
        with patch("app_core.http.workspaces.accept_operation", side_effect=RuntimeError("receipt_write_failed")):
            self.assertEqual(self.respond().status_code, 503)
        self.assertFalse(HostedOperationReceipt.objects.filter(command="respondQuestion").exists())
        self.assertFalse(self.answers().exists())
        self.assertEqual(pending_question(self.run), (self.question, False))
        self.assertEqual(self.respond().status_code, 202)
        self.assertEqual(self.answers().count(), 1)
        self.assertEqual(AgentRun.objects.count(), 1)

    def test_authority_and_question_target_are_rechecked_before_answer(self):
        first = self.respond()
        self.assertEqual(first.status_code, 202, first.content)
        alternate = self.url.replace(self.question["questionId"], "question-2")
        self.assertEqual(self.client.post(alternate, json.dumps(self.body), content_type="application/json").status_code, 409)
        WorkspaceMembership.objects.filter(workspace=self.workspace, user=self.user).delete()
        self.assertEqual(self.respond().status_code, 404)
        self.assertEqual(self.answers().count(), 1)

    def test_forward_migration_refuses_legacy_wait_without_inventing_question_body(self):
        migration = importlib.import_module("app_core.migrations.0040_question_responses")
        with connection.cursor() as cursor:
            cursor.execute("CREATE SCHEMA IF NOT EXISTS runtime")
            cursor.execute("CREATE TABLE IF NOT EXISTS runtime.checkpoints(checkpoint_id text PRIMARY KEY,kind text NOT NULL,"
                "session_id text NOT NULL,turn_id text NOT NULL,status text NOT NULL,done_reason text,updated_at_ms bigint NOT NULL,payload_json text NOT NULL)")
            cursor.execute("INSERT INTO runtime.checkpoints(checkpoint_id,kind,session_id,turn_id,status,done_reason,updated_at_ms,payload_json) "
                "VALUES('legacy-question-test','wait',%s,'turn','paused_question','question',1,%s)",
                [self.run.session_id, json.dumps({"schema": "runtime.await_question.v1"})])
        try:
            with connection.schema_editor() as editor:
                with self.assertRaisesRegex(RuntimeError, "legacy_question_wait_requires_authoritative_reconstruction"):
                    migration.reject_unreconstructable_question_waits(None, editor)
        finally:
            with connection.cursor() as cursor:
                cursor.execute("DELETE FROM runtime.checkpoints WHERE checkpoint_id='legacy-question-test'")
        with connection.schema_editor() as editor:
            migration.reject_unreconstructable_question_waits(None, editor)
