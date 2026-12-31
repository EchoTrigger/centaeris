"""Exercise compaction through accepted Web turns, quota receipts and lease takeover."""
from contextlib import contextmanager
import json
from unittest.mock import patch

from django.test import TransactionTestCase
from django.utils import timezone

from .chat_dispatch import ChatDispatch
from .model_quota_dispatch import model_settlement
from .models import AgentRun, ModelRunLog, ProviderCredential
from .test_quota_dispatch import create_model
from .test_workspace_run_lease import WebRunFixture
from .workspace_run_lease import WorkspaceLeaseLost, cancel_workspace_run, claim_workspace_run


def success(text, tokens=12):
    output = [{"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}]
    return {"op": "settle", "status": "success", "error": "", "response": {"output": output},
            "usage": {"total_tokens": tokens}}


REJECTED = {"op": "settle", "status": "unmetered_rejection", "error": "context_length_exceeded", "usage": None}


class ChatCompactionTests(WebRunFixture, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        self.model = create_model(self.workspace)
        self.run_record = self.submit()
        request = self.start()
        self.assertEqual(request["context"], {"window": self.model.contextTokens, "turnEnds": []})
        self.answer("original")
        self.initial = self.follow("second")

    def start(self):
        self.dispatch = ChatDispatch(claim_workspace_run(self.run_record.pk))
        return self.dispatch.start(True)

    def follow(self, prompt):
        response = self.post(f"{self.create_url}/{self.run_record.session_id}/messages",
                             operationId=prompt, text=prompt)
        self.assertEqual(response.status_code, 202, response.content)
        self.run_record = AgentRun.objects.get(pk=response.json()["agentRunId"])
        return self.start()

    def answer(self, text):
        self.dispatch.reserve("b" * 64)
        self.dispatch.receive(success(text))
        return self.dispatch.receive({"op": "continue", "finalOutput": text})

    def reserve_summary(self, through=2, fingerprint="a"):
        return self.dispatch.receive({"op": "reserve", "fingerprint": fingerprint * 64, "summaryThrough": through})

    def takeover(self):
        AgentRun.objects.filter(pk=self.run_record.pk).update(lease_expires_at=timezone.now())
        return self.start()

    def receipts(self):
        return ModelRunLog.objects.filter(agentRunId=self.run_record.pk).order_by("admittedAt")

    def test_private_summary_survives_lost_ack_takeover_and_later_turns(self):
        @contextmanager
        def lose_ack(attempt, **kwargs):
            with model_settlement(attempt, **kwargs) as receipt:
                yield receipt
            if not attempts:
                attempts.append(attempt.id)
                raise ValueError("model_quota_unavailable")
            attempts.append(attempt.id)

        self.assertEqual(self.initial["context"], {"window": self.model.contextTokens, "turnEnds": [2]})
        self.assertEqual(self.reserve_summary(), {"apiKey": "synthetic"})
        with self.assertRaisesRegex(ValueError, "chat_worker_message_invalid"):
            self.dispatch.receive({"op": "text", "text": "private"})
        attempts = []
        result = success("pri", 17)
        result["response"]["output"].extend(success("vate")["response"]["output"])
        with patch("app_core.chat_dispatch.model_settlement", lose_ack):
            self.dispatch.receive(result)
        event = self.run_record.events.get(payload__type="workspace_compaction")
        self.assertFalse(event.projects_to_agent_run_stream)
        receipt = self.receipts().get()
        self.assertEqual(attempts, [receipt.pk, receipt.pk])
        self.assertEqual((receipt.status, receipt.totalTokens), ("success", 17))
        self.assertFalse(self.run_record.events.filter(payload__type__in=(
            "model_response", "assistant_message", "assistant_text_delta",
        )).exists())
        request = self.takeover()
        expected = {"through": 2, "text": "private"}
        self.assertEqual(request["context"]["summary"], expected)
        self.assertEqual(request["messages"], self.initial["messages"])
        self.assertEqual(request["replay"], [])
        with self.assertRaisesRegex(ValueError, "chat_compaction_invalid"):
            self.reserve_summary()
        self.dispatch.reserve("b" * 64)
        self.dispatch.receive(success("second answer"))
        self.assertEqual(self.takeover()["replay"], [{"response": success("second answer")["response"]}])
        self.dispatch.finish(True)
        self.assertEqual(list(self.receipts().values_list("totalTokens", flat=True)), [17, 12])
        page = self.client.get(f"/api/sessions/{self.run_record.session_id}/transcript")
        self.assertEqual(page.status_code, 200)
        self.assertNotIn("private", str(page.json()))
        self.assertIn("second answer", str(page.json()))
        with patch("app_core.chat_dispatch.provider_client_options",
                   return_value={"default_headers": {"x-opencode-session": "different"}}):
            later = self.follow("third")
        self.assertEqual(later["context"], {"window": self.model.contextTokens, "turnEnds": [2, 4], "summary": expected})
        self.assertEqual([m["content"] for m in later["messages"]], ["hello", "original", "second", "second answer", "third"])

    def test_one_boundary_for_all_accepted_supplements_and_incremental_summary(self):
        self.reserve_summary()
        self.dispatch.receive(success("first summary"))
        url = f"/api/sessions/{self.run_record.session_id}/agent-runs/{self.run_record.pk}/supplements"
        data = {"supplementId": "more", "message": "correction"}
        self.assertEqual(self.client.post(url, json.dumps(data), content_type="application/json").status_code, 202)
        self.assertEqual(self.answer("draft"), {"messages": [{"role": "user", "content": "correction"}]})
        self.answer("corrected")
        request = self.follow("third")
        self.assertEqual(request["context"]["turnEnds"], [2, 6])
        for through in (0, 1, True, 2, 4, 7, "6", None):
            with self.subTest(through=through), self.assertRaises(ValueError):
                self.reserve_summary(through)
        self.assertFalse(self.receipts().exists())
        self.reserve_summary(6)
        self.dispatch.receive(success("updated"))
        reloaded = self.takeover()
        self.assertEqual(reloaded["context"]["summary"], {"through": 6, "text": "updated"})
        self.assertEqual(reloaded["messages"], request["messages"])
        self.assertIn({"role": "user", "content": "correction"}, reloaded["messages"])

    def test_truncation_charges_once_and_keeps_the_last_complete_summary(self):
        self.reserve_summary()
        self.dispatch.receive(success("complete"))
        self.answer("not covered")
        self.follow("third")
        self.reserve_summary(4)
        self.dispatch.receive({"op": "settle", "status": "error", "error": "summary_truncated",
                               "usage": {"total_tokens": 31}})
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            self.reserve_summary(4)
        self.assertEqual(self.receipts().get().totalTokens, 31)
        self.dispatch.finish(False)
        event = self.run_record.events.get(payload__type="agent_run_failed")
        self.assertEqual(event.payload["payload"]["message"], "incomplete_output_token_limit")
        later = self.follow("fourth")
        self.assertEqual(later["context"]["summary"], {"through": 2, "text": "complete"})
        self.assertIn({"role": "assistant", "content": "not covered"}, later["messages"])

    def test_truncation_without_native_total_keeps_hold_and_reason_across_takeover(self):
        self.reserve_summary()
        self.dispatch.receive({"op": "settle", "status": "error", "error": "summary_truncated",
                               "usage": {"prompt_tokens": 51, "completion_tokens": 9}})
        self.assertEqual(self.dispatch.failure, "incomplete_output_token_limit")
        with self.assertRaisesRegex(ValueError, "incomplete_output_token_limit"):
            self.takeover()
        self.dispatch.finish(False)
        receipt = self.receipts().get()
        self.assertEqual((receipt.status, receipt.error, receipt.promptTokens, receipt.completionTokens),
                         ("error", "summary_truncated", 51, 9))
        self.assertIsNone(receipt.totalTokens)
        self.assertEqual(receipt.estimatedTokens, self.model.contextTokens)
        self.assertFalse(self.run_record.events.filter(payload__type="workspace_compaction").exists())
        event = self.run_record.events.get(payload__type="agent_run_failed")
        self.assertEqual(event.payload["payload"]["message"], "incomplete_output_token_limit")

    def test_tool_call_in_summary_never_dispatches_or_advances_history(self):
        self.reserve_summary()
        message = success("draft")
        message["response"]["output"].append(
            {"type": "function_call", "name": "list_agents", "arguments": "{}", "callId": "hidden"},
        )
        with self.assertRaisesRegex(ValueError, "chat_response_invalid"):
            self.dispatch.receive(message)
        self.assertEqual(self.receipts().get().totalTokens, 12)
        self.assertFalse(self.run_record.events.filter(payload__type__in=("tool_call", "workspace_compaction")).exists())
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            self.takeover()

    def test_summary_cancellation_keeps_usage_without_publishing(self):
        self.reserve_summary()
        cancel_workspace_run(self.run_record)
        with self.assertRaises(WorkspaceLeaseLost):
            self.dispatch.receive(success("private"))
        self.assertEqual(self.receipts().get().totalTokens, 12)
        self.assertFalse(self.run_record.events.filter(payload__type="workspace_compaction").exists())

    def test_unsettled_summary_blocks_takeover_and_keeps_its_hold(self):
        self.reserve_summary()
        with patch("app_core.chat_dispatch.credential_for_model") as lookup:
            with self.assertRaisesRegex(ValueError, "provider_outcome_unknown"):
                self.takeover()
            lookup.assert_not_called()
        self.dispatch.finish(False)
        receipt = self.receipts().get()
        self.assertEqual((receipt.status, receipt.estimatedTokens), ("pending", self.model.contextTokens))
        self.assertFalse(self.run_record.events.filter(payload__type="workspace_compaction").exists())

    def test_proven_unsent_summary_cannot_become_a_main_request_after_takeover(self):
        self.reserve_summary()
        self.dispatch.receive({"op": "settle", "status": "not_sent", "usage": None, "error": "provider_unavailable"})
        self.assertEqual(self.takeover()["context"], self.initial["context"])
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            self.dispatch.reserve("a" * 64)
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            self.reserve_summary(fingerprint="c")
        self.reserve_summary()
        self.dispatch.receive(success("saved"))
        self.assertEqual(self.takeover()["context"]["summary"], {"through": 2, "text": "saved"})
        self.assertEqual(list(self.receipts().values_list("status", flat=True)), ["not_sent", "success"])

    def test_inconsistent_sequence_cannot_cover_authorized_messages(self):
        self.reserve_summary()
        self.dispatch.receive(success("private"))
        event = self.run_record.events.get(payload__type="workspace_compaction")
        event.payload["payload"]["throughSequence"] += 1
        self.run_record.events.filter(pk=event.pk).update(payload=event.payload)
        with self.assertRaisesRegex(ValueError, "chat_response_conflict"):
            self.takeover()

    def test_rotated_route_cannot_resume_an_accepted_summary(self):
        self.reserve_summary()
        self.dispatch.receive(success("private"))
        ProviderCredential.objects.filter(provider=self.model.provider).update(version=2)
        with self.assertRaisesRegex(ValueError, "chat_response_conflict"):
            self.takeover()

    def test_takeover_replays_only_main_tool_batches_across_summary(self):
        tool = {"type": "function_call", "name": "count_words", "arguments": '{"text":"two words"}', "callId": "x"}
        call = {"op": "beginTool", "name": "count_words", "arguments": {"text": "two words"}, "callId": "x"}
        self.dispatch.reserve("d" * 64)
        response = {"output": [tool]}
        first = success("unused") | {"response": response}
        first["usage"]["prompt_tokens"] = 10
        self.dispatch.receive(first)
        with self.assertRaisesRegex(ValueError, "chat_attempt_invalid"):
            self.reserve_summary()
        self.assertEqual(self.dispatch.receive(call), {"result": "2"})
        self.reserve_summary()
        self.dispatch.receive(success("summary"))
        request = self.takeover()
        self.assertEqual(request["replay"], [{"response": response}])
        self.assertNotIn("replayInputTokens", request["context"])
        self.assertEqual(self.dispatch.receive(call), {"result": "2"})
        self.assertEqual(self.run_record.events.filter(payload__type="tool_result").count(), 1)

        self.dispatch.reserve("e" * 64)
        second = {"output": [tool | {"callId": "y"}]}
        self.dispatch.receive({"op": "settle", "status": "success", "error": "", "response": second,
                               "usage": {"prompt_tokens": 18000, "total_tokens": 18005}})
        resumed = self.takeover()
        self.assertEqual(resumed["context"]["replayInputTokens"], 18000)
        self.assertEqual(resumed["replay"], [{"response": response}, {"response": second}])
        self.assertEqual(self.dispatch.receive(call), {"result": "2"})
        self.assertEqual(self.dispatch.receive(call | {"callId": "y"}), {"result": "2"})
        self.dispatch.reserve("b" * 64)
        self.dispatch.receive(success("done"))
        self.assertNotIn("replayInputTokens", self.takeover()["context"])
        self.dispatch.receive(call)
        self.dispatch.receive(call | {"callId": "y"})
        self.dispatch.finish(True)
        self.assertEqual(self.receipts().count(), 4)
        self.assertEqual(self.run_record.events.filter(payload__type="tool_result").count(), 2)

    def test_context_rejection_allows_one_new_main_fingerprint_after_summary(self):
        self.dispatch.reserve("f" * 64)
        self.dispatch.receive(REJECTED)
        self.assertEqual(self.takeover()["context"], self.initial["context"] | {"retry": "shorten"})
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            self.dispatch.reserve("f" * 64)
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            self.dispatch.reserve("c" * 64)
        self.reserve_summary()
        self.dispatch.receive(success("summary"))
        request = self.takeover()
        self.assertEqual(request["replay"], [])
        self.assertEqual(request["context"]["retry"], "resume")
        self.assertNotIn("rejectedTurn", request["context"])
        self.assertEqual(request["context"]["summary"], {"through": 2, "text": "summary"})
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            self.dispatch.reserve("f" * 64)
        self.dispatch.reserve("c" * 64)
        self.dispatch.receive(REJECTED)
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            self.dispatch.reserve("d" * 64)
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            self.takeover()
        self.assertEqual(list(self.receipts().values_list("estimatedTokens", flat=True)), [0, self.model.contextTokens, 0])

    def test_existing_summary_allows_shorter_input_without_a_second_summary(self):
        self.reserve_summary()
        self.dispatch.receive(success("summary"))
        self.dispatch.reserve("d" * 64)
        self.dispatch.receive(REJECTED)
        self.dispatch.reserve("e" * 64)
        self.dispatch.receive(success("shorter"))
        request = self.takeover()
        self.assertEqual(request["replay"], [{"response": success("shorter")["response"]}])
        self.assertEqual(request["context"]["retry"], "used")
        self.assertEqual(request["context"]["rejectedTurn"], 0)
        self.dispatch.finish(True)

    def test_rejected_turn_survives_later_supplement_and_tool_takeover(self):
        url = f"/api/sessions/{self.run_record.session_id}/agent-runs/{self.run_record.pk}/supplements"

        def supplement(key, answer):
            data = {"supplementId": key, "message": key}
            self.assertEqual(self.client.post(url, json.dumps(data), content_type="application/json").status_code, 202)
            self.assertEqual(self.answer(answer), {"messages": [{"role": "user", "content": key}]})

        supplement("old", "first")
        self.dispatch.reserve("d" * 64)
        self.dispatch.receive(REJECTED)
        self.reserve_summary()
        self.dispatch.receive(success("summary"))
        supplement("new", "shorter")
        tool = {"type": "function_call", "name": "list_agents", "arguments": "{}", "callId": "list"}
        self.dispatch.reserve("e" * 64)
        self.dispatch.receive({"op": "settle", "status": "success", "error": "", "response": {"output": [tool]},
                               "usage": {"prompt_tokens": 18000, "total_tokens": 18005}})
        request = self.takeover()
        self.assertEqual(request["context"]["retry"], "used")
        self.assertEqual(request["context"]["rejectedTurn"], 1)
        self.assertEqual(request["context"]["replayInputTokens"], 18000)
        self.assertEqual(request["replay"], [{"response": success("first")["response"]},
                                              {"response": success("shorter")["response"]},
                                              {"response": {"output": [tool]}}])

    def test_context_rejection_cannot_override_streamed_output(self):
        self.dispatch.reserve("f" * 64)
        self.dispatch.receive({"op": "text", "text": "partial"})
        self.dispatch.receive(REJECTED)
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            self.reserve_summary()
        with self.assertRaisesRegex(ValueError, "provider_outcome_unknown"):
            self.takeover()
        self.assertEqual(self.receipts().get().estimatedTokens, self.model.contextTokens)

    def test_reported_usage_disqualifies_an_unmetered_retry(self):
        self.dispatch.reserve("f" * 64)
        self.dispatch.receive(REJECTED | {"usage": {"total_tokens": 3}})
        with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
            self.reserve_summary()
        receipt = self.receipts().get()
        self.assertEqual((receipt.status, receipt.totalTokens), ("error", 3))

    def test_ordinary_rejection_cannot_change_fingerprint_or_start_summary(self):
        self.dispatch.reserve("f" * 64)
        self.dispatch.receive(REJECTED | {"error": "provider_request_rejected"})
        for fingerprint in ("a", "f"):
            with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
                self.dispatch.reserve(fingerprint * 64)
            with self.assertRaisesRegex(ValueError, "chat_retry_denied"):
                self.reserve_summary(fingerprint=fingerprint)

    def test_local_context_failure_is_visible_without_a_request(self):
        self.assertEqual(self.dispatch.receive({"op": "contextExceeded"}), {})
        self.dispatch.finish(False)
        self.assertFalse(self.receipts().exists())
        failure = self.run_record.events.get(payload__type="agent_run_failed")
        self.assertEqual(failure.payload["payload"]["message"], "context_length_exceeded")
