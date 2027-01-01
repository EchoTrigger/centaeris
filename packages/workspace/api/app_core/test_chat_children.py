"""Run delegated chat through admitted Web leases and the existing usage ledger."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
from threading import Event
from unittest.mock import patch

from django.db import connections
from django.test import TransactionTestCase
from django.utils import timezone

from .chat_children import _claim, child_attempts, child_tool, children_ready_to_park, validate_child
from .chat_inputs import ask, pending_question, respond
from .chat_dispatch import ChatDispatch
from .models import AgentRun, ChatChild, ModelRunLog, ProviderCredential, WorkspaceModelAccess
from .test_quota_dispatch import create_model
from .test_workspace_run_lease import WebRunFixture
from .workspace_run_lease import WorkspaceLeaseLost, cancel_workspace_run, claim_workspace_run


class ChatChildTests(WebRunFixture, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        self.model = create_model(self.workspace)
        self.model.resolvedApi = self.model.apiOverride = "openai-completions"
        self.model.save()
        self.run_record = self.submit()
        self.lease = claim_workspace_run(self.run_record.pk)
        self.parent = ChatDispatch(self.lease)
        self.parent.start(True)
        self.url = f"/api/sessions/{self.run_record.session_id}/subagents"

    def invoke(self, tool="spawn_agent", call="task", **kwargs):
        if tool in ("spawn_agent", "followup_task"):
            kwargs = {"description": "Summarize", "prompt": "Report", **kwargs}
        return json.loads(child_tool(self.lease, call, tool, kwargs))

    def start(self):
        child = _claim()
        payload = child.start(True)
        self.assertFalse(payload["tools"])
        self.assertNotIn("apiKey", payload)
        self.assertEqual(child.receive({"op": "reserve", "fingerprint": "a" * 64}), {"apiKey": "synthetic"})
        return child

    @staticmethod
    def settle(child, text="Done"):
        child.receive({
            "op": "settle", "status": "success", "error": "",
            "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 12},
            "response": {"output": [{"type": "message", "role": "assistant",
                                     "content": [{"type": "output_text", "text": text}]}]},
        })

    def test_create_once_deliver_and_see_scoped_history(self):
        job = self.invoke()
        self.assertEqual(self.invoke(), job)
        with self.assertRaisesRegex(ValueError, "chat_child_conflict"):
            self.invoke(prompt="Other")
        child = self.start()
        self.assertIsNone(_claim())
        self.settle(child)
        child.finish(True)
        self.assertEqual(self.invoke("wait_agent", task_id=job["taskId"])["result"], "Done")
        row = ModelRunLog.objects.get()
        self.assertEqual((row.agentRunId, row.userId, row.workspaceId), (self.run_record.pk, self.user.pk, self.workspace.pk))
        self.assertEqual((row.promptTokens, row.completionTokens, row.totalTokens), (8, 2, 12))
        self.assertEqual(list(child_attempts(self.run_record)), [row.pk])
        self.assertEqual(self.invoke("list_agents")["tasks"][0]["status"], "succeeded")
        agent, = self.client.get(self.url).json()["agents"]
        self.assertEqual((agent["runtimeJobId"], agent["callId"]), (job["taskId"], "task"))
        detail = self.client.get(f"{self.url}/{job['taskId']}").json()
        self.assertEqual([message["content"] for message in detail["messages"]], ["Report", "Done"])
        other = self.submit("other")
        response = self.client.get(f"/api/sessions/{other.session_id}/subagents/{job['taskId']}")
        self.assertEqual(response.status_code, 404)
        with self.assertRaisesRegex(ValueError, "chat_task_missing"):
            child_tool(claim_workspace_run(other.pk), "wait", "wait_agent", {"task_id": job["taskId"]})

    def test_messages_child_and_parent_use_the_admitted_protocol_even_after_a_route_edit(self):
        self.model.resolvedApi = self.model.apiOverride = "anthropic-messages"
        self.model.save()
        self.parent = ChatDispatch(self.lease)
        self.assertEqual(self.parent.start(True)["api"], "anthropic-messages")
        self.invoke()
        child = self.start()
        self.parent.reserve("c" * 64)
        self.model.resolvedApi = self.model.apiOverride = "openai-completions"
        self.model.save()
        for dispatch in (child, self.parent):
            dispatch.receive({
                "op": "settle", "status": "success", "error": "",
                "usage": {"prompt_tokens": 7220, "completion_tokens": 560, "prompt_cache_hit_tokens": 4096,
                          "cache_creation_input_tokens": 1024},
                "response": {"output": [{"type": "message", "role": "assistant",
                                         "content": [{"type": "output_text", "text": "Done"}]}]},
            })
        self.assertEqual(ModelRunLog.objects.filter(estimatedTokens=7780, totalTokens=None).count(), 2)

    def test_retry_keeps_both_child_attempts_out_of_parent_replay(self):
        job = self.invoke()
        child = self.start()
        child.receive({"op": "settle", "status": "unmetered_rejection", "usage": None, "error": "rate_limited"})
        self.assertEqual(ChatChild.objects.get().status, "running")
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            child.receive({"op": "reserve", "fingerprint": "b" * 64})
        child.receive({"op": "reserve", "fingerprint": "a" * 64})
        self.settle(child)
        child.finish(True)
        self.assertEqual(self.invoke("wait_agent", task_id=job["taskId"])["result"], "Done")
        self.assertEqual(set(child_attempts(self.run_record)), set(ModelRunLog.objects.values_list("id", flat=True)))
        self.assertEqual(ModelRunLog.objects.get(status="error").estimatedTokens, 0)
        self.assertEqual(ModelRunLog.objects.get(status="success").totalTokens, 12)
        AgentRun.objects.filter(pk=self.run_record.pk).update(lease_expires_at=timezone.now())
        parent = ChatDispatch(claim_workspace_run(self.run_record.pk))
        self.assertEqual(parent.start(True)["replay"], [])
        parent.reserve("c" * 64)

    def test_takeover_rechecks_unsent_receipt_and_stops_after_one_retry(self):
        self.invoke()
        first = self.start()
        unsent = {"op": "settle", "status": "not_sent", "usage": None, "error": "provider_unavailable"}
        first.receive(unsent)
        ChatChild.objects.update(lease_expires_at=timezone.now())
        second = _claim()
        with self.assertRaises(WorkspaceLeaseLost):
            first.receive({"op": "reserve", "fingerprint": "a" * 64})
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            second.receive({"op": "reserve", "fingerprint": "b" * 64})
        second.receive({"op": "reserve", "fingerprint": "a" * 64})
        second.receive(unsent)
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            second.receive({"op": "reserve", "fingerprint": "a" * 64})
        self.assertEqual(ChatChild.objects.get().status, "failed")
        self.assertEqual(ModelRunLog.objects.filter(status="not_sent", estimatedTokens=0).count(), 2)
        self.assertIsNone(_claim())

    def test_retry_requires_an_explicit_release_without_wait_or_output(self):
        for index, (error, draft, usage, hold) in enumerate([
            ("rate_limited_retry_after", False, None, 0),
            ("rate_limited", True, None, self.model.contextTokens),
            ("rate_limited", False, {"total_tokens": 0}, self.model.contextTokens),
        ]):
            with self.subTest(error=error, draft=draft, usage=usage):
                task = self.invoke(call=f"task-{index}")
                child = self.start()
                if draft:
                    child.receive({"op": "text", "text": "draft"})
                child.receive({"op": "settle", "status": "unmetered_rejection", "usage": usage, "error": error})
                with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
                    child.receive({"op": "reserve", "fingerprint": "a" * 64})
                job = ChatChild.objects.get(pk=task["taskId"])
                self.assertEqual((job.status, job.result), ("failed", ""))
                self.assertEqual(ModelRunLog.objects.get(pk=job.attempt_id).estimatedTokens, hold)
        self.assertEqual(ModelRunLog.objects.count(), 3)

    def test_child_takeover_after_confirmed_rate_limit_keeps_one_retry(self):
        self.invoke()
        first = self.start()
        limited = {"op": "settle", "status": "unmetered_rejection", "usage": None, "error": "rate_limited"}
        first.receive(limited)
        ChatChild.objects.update(lease_expires_at=timezone.now())
        second = self.start()
        second.receive(limited)
        self.assertEqual(ChatChild.objects.get().status, "failed")
        self.assertEqual(ModelRunLog.objects.filter(status="error", estimatedTokens=0).count(), 2)
        self.assertIsNone(_claim())

    def test_retry_rechecks_model_authority_and_credential(self):
        self.invoke()
        child = self.start()
        child.receive({"op": "settle", "status": "unmetered_rejection", "usage": None, "error": "rate_limited"})
        ProviderCredential.objects.filter(provider=self.model.provider).update(version=2)
        with self.assertRaises(WorkspaceLeaseLost):
            child.receive({"op": "reserve", "fingerprint": "a" * 64})
        WorkspaceModelAccess.objects.filter(workspace=self.workspace).delete()
        with self.assertRaises(WorkspaceLeaseLost):
            child.receive({"op": "reserve", "fingerprint": "a" * 64})
        self.assertEqual(ModelRunLog.objects.get().estimatedTokens, 0)

    def test_missing_committed_rejection_evidence_blocks_child_takeover(self):
        self.invoke()
        child = self.start()
        child.receive({"op": "settle", "status": "unmetered_rejection", "usage": None, "error": "rate_limited"})
        ModelRunLog.objects.update(receiptDigest=None)
        ChatChild.objects.update(lease_expires_at=timezone.now())
        self.assertIsNone(_claim())
        self.assertEqual(ChatChild.objects.get().status, "failed")
        self.assertEqual(ModelRunLog.objects.count(), 1)

    def test_followup_is_ordered_and_context_is_local_to_the_agent(self):
        first = self.invoke()
        self.invoke("followup_task", "second", agent_id=first["agentId"], prompt="Again")
        first_child = self.start()
        self.assertIsNone(_claim())
        self.settle(first_child)
        self.assertEqual([m["content"] for m in _claim().start(True)["messages"]], ["Report", "Done", "Again"])

    def test_cancel_one_child_does_not_cancel_the_parent_or_another_agent(self):
        first = self.invoke()
        child = self.start()
        other = self.invoke(call="other")
        self.assertEqual(self.invoke("interrupt_agent", task_id=first["taskId"])["status"], "cancelled")
        with self.assertRaises(WorkspaceLeaseLost):
            child.renew(child)
        self.settle(child)
        self.assertEqual(ModelRunLog.objects.get().totalTokens, 12)
        self.assertEqual(self.invoke("wait_agent", task_id=first["taskId"])["result"], "")
        self.assertEqual(_claim().task.pk, other["taskId"])

    def test_parent_cancel_discards_answer_but_retains_native_usage(self):
        self.invoke()
        child = self.start()
        cancel_workspace_run(self.run_record)
        self.settle(child)
        self.assertEqual(ChatChild.objects.get().result, "")
        self.assertEqual(ModelRunLog.objects.get().totalTokens, 12)
        self.assertIsNone(_claim())

    def test_reclaim_only_before_send_and_fence_old_owner(self):
        self.invoke()
        stale = _claim()
        ChatChild.objects.update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        replacement = _claim()
        with self.assertRaises(WorkspaceLeaseLost):
            stale.receive({"op": "reserve", "fingerprint": "a" * 64})
        self.assertFalse(ModelRunLog.objects.exists())
        replacement.receive({"op": "reserve", "fingerprint": "a" * 64})
        ChatChild.objects.update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertIsNone(_claim())
        self.settle(replacement)
        job = ChatChild.objects.get()
        self.assertEqual((job.status, job.result), ("failed", ""))
        self.assertEqual(ModelRunLog.objects.get().totalTokens, 12)

    def resume_parent(self):
        question, _ = pending_question(self.run_record)
        respond(self.run_record, continuation_id=question["continuationId"], question_id=question["questionId"],
                action="skip", answer=None, operation_id="continue")
        self.lease = claim_workspace_run(self.run_record.pk)

    def test_question_wait_drains_a_dispatched_child_without_holding_the_parent_lock(self):
        job = self.invoke()
        child = self.start()
        waiting = Event()

        def ready(run):
            if children_ready_to_park(run):
                return True
            waiting.set()
            return False

        def question():
            try:
                return ask(self.lease, "ask", {"question": "What?", "options": []})
            finally:
                connections.close_all()

        with patch("app_core.chat_inputs.children_ready_to_park", ready), ThreadPoolExecutor(1) as pool:
            pending = pool.submit(question)
            try:
                self.assertTrue(waiting.wait(timeout=5))
                self.assertFalse(pending.done())
                child.renew(child)
            finally:
                self.settle(child)
            self.assertIsNone(pending.result(timeout=5))
        self.assertIsNone(claim_workspace_run(self.run_record.pk))
        self.resume_parent()
        self.assertEqual(self.invoke("wait_agent", task_id=job["taskId"])["result"], "Done")
        self.assertEqual(ModelRunLog.objects.count(), 1)
        self.assertIsNone(_claim())

    def test_question_releases_unsent_child_to_the_next_parent_lease(self):
        self.invoke()
        stale = _claim()
        self.assertIsNone(ask(self.lease, "ask", {"question": "What?", "options": []}))
        self.assertIsNone(_claim())
        self.resume_parent()
        replacement = self.start()
        with self.assertRaises(WorkspaceLeaseLost):
            stale.receive({"op": "reserve", "fingerprint": "b" * 64})
        self.settle(replacement)
        self.assertEqual(ChatChild.objects.get().result, "Done")
        self.assertEqual(ModelRunLog.objects.count(), 1)

    def test_question_cannot_authorize_late_publication_by_an_expired_child(self):
        self.invoke()
        stale = self.start()
        ChatChild.objects.update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertIsNone(ask(self.lease, "ask", {"question": "What?", "options": []}))
        self.resume_parent()
        self.settle(stale)
        job = ChatChild.objects.get()
        self.assertEqual((job.status, job.result), ("failed", ""))
        self.assertEqual(ModelRunLog.objects.get().totalTokens, 12)
        self.assertIsNone(_claim())

    def test_parent_takeover_fences_child_even_if_its_own_lease_has_not_expired(self):
        self.invoke()
        child = self.start()
        AgentRun.objects.filter(pk=self.run_record.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertIsNotNone(claim_workspace_run(self.run_record.pk))
        self.settle(child)
        self.assertEqual(ChatChild.objects.get().result, "")
        self.assertEqual(ModelRunLog.objects.get().totalTokens, 12)

    def test_credential_rotation_or_access_loss_before_send_releases_no_key(self):
        self.invoke()
        child = _claim()
        child.start(True)
        ProviderCredential.objects.filter(provider=self.model.provider).update(version=2)
        with self.assertRaises(WorkspaceLeaseLost):
            child.receive({"op": "reserve", "fingerprint": "a" * 64})
        WorkspaceModelAccess.objects.filter(workspace=self.workspace).delete()
        with self.assertRaises(WorkspaceLeaseLost):
            child.renew(child)
        self.assertFalse(ModelRunLog.objects.exists())

    def test_wait_bounds_the_summary_and_preserves_the_complete_detail(self):
        job = self.invoke()
        self.settle(self.start(), "x" * 16001)
        summary = self.invoke("wait_agent", task_id=job["taskId"])
        self.assertTrue(summary["truncated"])
        self.assertEqual(len(summary["result"]), 16000)
        detail = self.client.get(f"{self.url}/{job['taskId']}").json()
        self.assertEqual(len(detail["messages"][-1]["content"]), 16001)

    def test_derived_prompt_cannot_be_sent_after_input_revocation(self):
        self.invoke()
        child = _claim()
        child.start(True)
        with patch("app_core.chat_inputs.recheck_inputs", side_effect=ValueError("attachment_revoked")):
            with self.assertRaisesRegex(ValueError, "attachment_revoked"):
                child.receive({"op": "reserve", "fingerprint": "a" * 64})
        self.assertFalse(ModelRunLog.objects.exists())

    def test_schema_rejects_nested_tools_and_unknown_fields(self):
        for name, args in [
            ("spawn_agent", {"prompt": "x", "description": "desc", "tools": True}),
            ("list_agents", {"runId": self.run_record.pk}),
            ("followup_task", {"prompt": "next", "description": "more", "agent_id": "not-a-child"}),
            ("wait_agent", {"task_id": "another"}),
        ]:
            with self.assertRaises(ValueError):
                validate_child(name, args)
