"""Exercise the last pre-send gate on real accepted Web runs."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from .chat_dispatch import ChatDispatch
from .model_quota_dispatch import model_settlement
from .models import AgentRun, ModelRunLog, ProviderCredential, WorkspaceModelAccess
from .test_quota_dispatch import create_model
from .test_workspace_run_lease import WebRunFixture
from .workspace_chat import append_locked
from .workspace_run_lease import (
    WorkspaceLeaseLost, cancel_workspace_run, claim_workspace_run, guard_workspace_run, renew_workspace_run,
)


class ChatDispatchTests(WebRunFixture, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        self.model = create_model(self.workspace)
        self.model.resolvedApi = "openai-completions"
        self.model.apiOverride = self.model.resolvedApi
        self.model.save()
        self.run_record = self.submit()
        self.dispatch = ChatDispatch(claim_workspace_run())
        self.request = self.dispatch.start(tools=True)

    def test_settlement_is_independent_of_session_authority(self):
        self.assertNotIn("apiKey", self.request)
        self.assertEqual(self.dispatch.reserve("a" * 64), {"apiKey": "synthetic"})
        cancel_workspace_run(self.run_record)
        self.dispatch.receive({
            "op": "settle", "status": "cancelled", "error": "cancelled",
            "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 12},
        })
        row = ModelRunLog.objects.get()
        self.assertEqual((row.promptTokens, row.completionTokens, row.totalTokens), (8, 2, 12))
        self.assertEqual(row.userId, self.user.pk)
        self.assertEqual(row.agentRunId, self.run_record.pk)
        with self.assertRaises(WorkspaceLeaseLost):
            self.dispatch.receive({"op": "text", "text": "too late"})

    def test_credential_rotation_before_continuation_rolls_back_reservation(self):
        self.dispatch.reserve("b" * 64)
        self.dispatch.receive({
            "op": "settle", "status": "success", "usage": {"total_tokens": 0}, "error": "",
            "response": {"output": [{"type": "function_call", "name": "count_words",
                                     "callId": "call", "arguments": '{"text":"a b"}'}]},
        })
        self.dispatch.receive({
            "op": "beginTool", "callId": "call", "name": "count_words", "arguments": {"text": "a b"},
        })
        ProviderCredential.objects.filter(provider=self.model.provider).update(version=2)
        with self.assertRaisesRegex(ValueError, "chat_route_changed"):
            self.dispatch.reserve("c" * 64)
        self.assertEqual(ModelRunLog.objects.get().totalTokens, 0)

    def test_expired_lease_never_releases_key(self):
        AgentRun.objects.filter(pk=self.run_record.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        with self.assertRaises(WorkspaceLeaseLost):
            self.dispatch.reserve("d" * 64)
        self.assertFalse(ModelRunLog.objects.exists())

    def test_model_access_revoked_before_retry(self):
        self.dispatch.reserve("e" * 64)
        self.dispatch.receive({
            "op": "settle", "status": "unmetered_rejection", "usage": None, "error": "rate_limited",
        })
        WorkspaceModelAccess.objects.filter(family_id=self.model.familyId).update(chat_all_members=False)
        with self.assertRaises(WorkspaceLeaseLost):
            self.dispatch.reserve("e" * 64)
        self.assertEqual(ModelRunLog.objects.get().estimatedTokens, 0)

    def test_unknown_outcome_preserves_hold_and_cannot_restart(self):
        self.dispatch.reserve("f" * 64)
        self.dispatch.finish(False)
        receipt = ModelRunLog.objects.get()
        self.assertIsNone(receipt.totalTokens)
        self.assertEqual(receipt.estimatedTokens, self.model.contextTokens)
        self.assertIsNone(claim_workspace_run())

    def test_truncated_stream_keeps_unknown_outcome_without_redispatch(self):
        self.dispatch.reserve("f" * 64)
        self.dispatch.receive({"op": "text", "text": "partial"})
        self.dispatch.receive({"op": "settle", "status": "error", "error": "provider_response_invalid", "usage": None})
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            self.dispatch.reserve("f" * 64)
        self.dispatch.finish(False)
        self.assertEqual(ModelRunLog.objects.get().estimatedTokens, self.model.contextTokens)
        event = self.run_record.events.get(payload__type="agent_run_failed")
        self.assertEqual(event.payload["payload"]["message"], "provider_outcome_unknown")

    def takeover(self):
        AgentRun.objects.filter(pk=self.run_record.pk).update(lease_expires_at=timezone.now())
        barrier = Barrier(2)

        def claim():
            try:
                barrier.wait(timeout=10)
                return claim_workspace_run(self.run_record.pk)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(claim) for _ in range(2)]
            leases = [task.result(timeout=15) for task in attempts]
        self.assertEqual(leases.count(None), 1)
        return ChatDispatch(next(lease for lease in leases if lease))

    @staticmethod
    def success(*calls):
        output = [
            {"type": "function_call", "name": "count_words", "arguments": '{"text":"one two"}', "callId": key}
            for key in calls
        ] or [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]}]
        return {
            "op": "settle", "status": "success", "error": "", "response": {"output": output},
            "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 12},
        }

    @staticmethod
    def begin(call_id):
        return {"op": "beginTool", "name": "count_words", "arguments": {"text": "one two"}, "callId": call_id}

    def test_proven_unsent_releases_original_hold_and_requires_fresh_admission(self):
        self.dispatch.reserve("f" * 64)
        self.dispatch.receive({"op": "settle", "status": "not_sent", "usage": None, "error": "provider_unavailable"})
        other = self.takeover()
        self.assertEqual(other.start(True)["replay"], [])
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            other.reserve("e" * 64)
        other.reserve("f" * 64)
        self.assertEqual(ModelRunLog.objects.get(status="not_sent").estimatedTokens, 0)
        self.assertEqual(ModelRunLog.objects.get(status="pending").estimatedTokens, self.model.contextTokens)
        with self.assertRaises(WorkspaceLeaseLost):
            self.dispatch.reserve("f" * 64)

    def test_confirmed_429_takeover_admits_one_identical_request(self):
        limited = {"op": "settle", "status": "unmetered_rejection", "usage": None, "error": "rate_limited"}
        self.dispatch.reserve("a" * 64)
        self.dispatch.receive(limited)
        other = self.takeover()
        self.assertEqual(other.start(True)["replay"], [])
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            other.reserve("b" * 64)
        other.reserve("a" * 64)
        other.receive(limited)
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            other.reserve("a" * 64)
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            self.takeover().start(True)
        self.assertEqual(ModelRunLog.objects.filter(estimatedTokens=0).count(), 2)

    def test_historical_429_without_retry_after_evidence_is_not_reissued(self):
        self.dispatch.reserve("a" * 64)
        with model_settlement(self.dispatch.pending.attempt, status="unmetered_rejection", error="rate_limited"):
            pass
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            self.takeover().start(True)
        self.assertEqual(ModelRunLog.objects.count(), 1)

    def test_retry_after_does_not_allow_a_new_admission_even_on_takeover(self):
        self.dispatch.reserve("a" * 64)
        self.dispatch.receive({
            "op": "settle", "status": "unmetered_rejection", "usage": None, "error": "rate_limited_retry_after",
        })
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            self.dispatch.reserve("a" * 64)
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            self.takeover().start(True)
        self.assertEqual(ModelRunLog.objects.get().estimatedTokens, 0)

    def test_zero_charge_is_not_proof_of_an_unmetered_release(self):
        self.dispatch.reserve("a" * 64)
        self.dispatch.receive({"op": "settle", "status": "error", "usage": None,
                               "error": "rate_limited_without_retry_after"})
        ModelRunLog.objects.update(estimatedTokens=0)
        with self.assertRaisesRegex(ValueError, "provider_outcome_unknown"):
            self.takeover().start(True)

    def test_missing_receipt_digest_blocks_unsent_takeover(self):
        self.dispatch.reserve("a" * 64)
        self.dispatch.receive({"op": "settle", "status": "not_sent", "usage": None, "error": "provider_unavailable"})
        ModelRunLog.objects.update(receiptDigest=None)
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            self.takeover().start(True)

    def test_completed_retry_survives_takeover_without_restarting_the_retry_loop(self):
        self.dispatch.reserve("a" * 64)
        self.dispatch.receive({
            "op": "settle", "status": "unmetered_rejection", "usage": None, "error": "rate_limited",
        })
        self.dispatch.reserve("a" * 64)
        self.dispatch.receive({"op": "text", "text": "done"})
        self.dispatch.receive(self.success())
        other = self.takeover()
        self.assertEqual(other.start(True)["replay"], [{"response": self.success()["response"]}])
        other.finish(True)
        self.assertEqual(ModelRunLog.objects.filter(status="success").count(), 1)

    def test_partial_stream_is_never_resent_and_late_receipt_cannot_publish(self):
        self.dispatch.reserve("a" * 64)
        self.dispatch.receive({"op": "text", "text": "partial"})
        other = self.takeover()
        with patch("app_core.chat_dispatch.credential_for_model") as lookup:
            with self.assertRaisesRegex(ValueError, "provider_outcome_unknown"):
                other.start(True)
            lookup.assert_not_called()
        other.finish(False)
        self.assertEqual(ModelRunLog.objects.get().estimatedTokens, self.model.contextTokens)
        with self.assertRaises(WorkspaceLeaseLost):
            self.dispatch.receive(self.success())
        self.assertEqual(ModelRunLog.objects.get().totalTokens, 12)
        self.assertFalse(self.run_record.events.filter(payload__type="model_response").exists())
        event = self.run_record.events.get(payload__type="agent_run_failed")
        self.assertEqual(event.payload["payload"]["message"], "provider_outcome_unknown")

    def test_lost_session_ack_replays_answer_without_new_attempt_or_duplicate_delta(self):
        self.dispatch.reserve("a" * 64)
        self.dispatch.receive({"op": "text", "text": "done"})
        self.dispatch.receive(self.success())
        other = self.takeover()
        self.assertEqual(other.start(True)["replay"], [{"response": self.success()["response"]}])
        with self.assertRaisesRegex(ValueError, "chat_attempt_invalid"):
            other.reserve("b" * 64)
        other.finish(True)
        with self.assertRaises(WorkspaceLeaseLost):
            self.dispatch.finish(True)
        events = self.run_record.events
        self.assertFalse(events.get(payload__type="model_response").projects_to_agent_run_stream)
        self.assertEqual(events.get(payload__type="assistant_message").payload["payload"]["modelMarkdown"], "done")
        self.assertEqual(events.filter(payload__type="agent_run_completed").count(), 1)
        self.assertIsNone(claim_workspace_run())
        self.assertEqual(ModelRunLog.objects.get().totalTokens, 12)

    def test_lost_commit_ack_retries_only_original_receipt(self):
        attempts = []

        @contextmanager
        def lose_once(attempt, **kwargs):
            attempts.append(attempt.id)
            with model_settlement(attempt, **kwargs) as receipt:
                yield receipt
            if len(attempts) == 1:
                raise ValueError("model_quota_unavailable")

        self.dispatch.reserve("a" * 64)
        with patch("app_core.chat_dispatch.model_settlement", lose_once):
            self.dispatch.receive(self.success("a"))
        log = ModelRunLog.objects.get()
        self.assertEqual(attempts, [log.pk, log.pk])
        self.assertEqual((log.promptTokens, log.completionTokens, log.totalTokens), (8, 2, 12))
        self.assertEqual(self.run_record.events.filter(payload__type="model_response").count(), 1)

    def test_worker_cannot_substitute_a_draft_for_the_settled_answer(self):
        self.dispatch.reserve("a" * 64)
        self.dispatch.receive({"op": "text", "text": "draft"})
        self.dispatch.receive(self.success())
        with self.assertRaisesRegex(ValueError, "chat_response_conflict"):
            self.dispatch.receive({"op": "continue", "finalOutput": "draft"})
        self.assertFalse(self.run_record.events.filter(payload__type="assistant_message").exists())
        self.dispatch.receive({"op": "continue", "finalOutput": "done"})
        message = self.run_record.events.get(payload__type="assistant_message")
        self.assertEqual(message.payload["payload"]["modelMarkdown"], "done")

    def test_partial_batch_reuses_results_and_requires_all_approved_operations(self):
        self.dispatch.reserve("a" * 64)
        self.dispatch.receive(self.success("a", "b"))
        self.assertEqual(self.dispatch.receive(self.begin("a")), {"result": "2"})
        with self.assertRaisesRegex(ValueError, "chat_worker_message_invalid"):
            self.dispatch.receive(self.begin("a") | {"op": "tool", "result": "99"})
        other = self.takeover()
        replay = other.start(True)["replay"]
        self.assertEqual(replay, [{"response": self.success("a", "b")["response"]}])
        self.assertEqual(other.receive(self.begin("a")), {"result": "2"})
        for message in (self.begin("c"), self.begin("b") | {"arguments": {"text": "changed"}}):
            with self.assertRaisesRegex(ValueError, "chat_worker_message_invalid"):
                other.receive(message)
        with self.assertRaisesRegex(ValueError, "chat_attempt_invalid"):
            other.reserve("b" * 64)
        self.assertEqual(other.receive(self.begin("b")), {"result": "2"})
        other.reserve("b" * 64)
        self.assertEqual(self.run_record.events.filter(payload__type="tool_call").count(), 2)
        self.assertEqual(self.run_record.events.filter(payload__type="tool_result").count(), 2)

    def test_dispatched_tool_without_a_result_is_not_reexecuted(self):
        self.dispatch.reserve("a" * 64)
        self.dispatch.receive(self.success("a"))
        with guard_workspace_run(self.dispatch.lease) as run:
            append_locked(run, ("tool_call", {
                "callId": f"{run.pk}:a", "toolName": "count_words",
                "normalizedInput": {"text": "one two"}, "displayTarget": "count_words", "providerId": "workspace",
            }))
        other = self.takeover()
        other.start(True)
        with self.assertRaisesRegex(ValueError, "chat_tool_outcome_unknown"):
            other.receive(self.begin("a"))
        other.finish(False)
        self.assertEqual(self.run_record.events.filter(payload__type="tool_call").count(), 1)
        self.assertFalse(self.run_record.events.filter(payload__type="tool_result").exists())
        event = self.run_record.events.get(payload__type="agent_run_failed")
        self.assertEqual(event.payload["payload"]["message"], "chat_tool_outcome_unknown")

    def test_model_revocation_frees_live_session_and_abandoned_lease_once(self):
        self.dispatch.reserve("a" * 64)
        abandoned = self.submit("abandoned")
        claim_workspace_run(abandoned.pk)
        AgentRun.objects.filter(pk=abandoned.pk).update(lease_expires_at=timezone.now())
        WorkspaceModelAccess.objects.filter(family_id=self.model.familyId).update(chat_all_members=False)
        with self.assertRaises(WorkspaceLeaseLost):
            renew_workspace_run(self.dispatch.lease)
        self.assertIsNone(claim_workspace_run())
        for run in (self.run_record, abandoned):
            run.refresh_from_db()
            self.assertEqual(run.status, "cancelled")
            self.assertIsNone(run.lease_token)
        with self.assertRaises(WorkspaceLeaseLost):
            self.dispatch.receive(self.success())
        self.assertEqual(ModelRunLog.objects.get().totalTokens, 12)
        self.assertEqual(self.run_record.events.filter(payload__type="agent_run_interrupted").count(), 1)

    def test_verified_image_bytes_reach_only_the_selected_turn(self):
        encoded = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/a8kAAAAASUVORK5CYII="
        with TemporaryDirectory() as storage, override_settings(MEDIA_ROOT=storage):
            accepted = self.client.post(self.submit_url, {
                "operationId": "image-upload", "text": "describe",
                "modelConfigRef": self.model.pk,
                "files": SimpleUploadedFile("input.png", base64.b64decode(encoded), content_type="image/png"),
            })
            self.assertEqual(accepted.status_code, 202, accepted.content)
            other = ChatDispatch(claim_workspace_run(accepted.json()["agentRunId"]))
            request = other.start(True)
            self.assertEqual(request["messages"][-1]["images"], ["data:image/png;base64," + encoded])
            ref, = AgentRun.objects.get(pk=other.lease.run_id).authorization.payload["messageAssetRefs"]
            self.assertIn(f"input.png (input_ref: {ref})", request["messages"][-1]["content"])
            self.assertEqual(other.reserve("c" * 64), {"apiKey": "synthetic"})
