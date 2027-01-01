"""Drive the Web operations against durable model and tool receipts."""
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone

from .chat_dispatch import ChatDispatch, _batch
from .chat_mcp import McpToolError
from .models import AgentRun, ModelRunLog, WorkspacePluginEnablement
from .presentation_activity import pending_agent_run_supplements, presentation_question
from .test_chat_mcp import install_notes
from .test_quota_dispatch import create_model
from .test_workspace_run_lease import WebRunFixture
from .workspace_chat import finish_chat
from .workspace_transcript import read_transcript_patches, worker_generation
from .workspace_run_lease import claim_workspace_run


class ChatContinuationTests(WebRunFixture, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        self.model = create_model(self.workspace)
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(PLUGIN_CATALOG_ROOT=self.root))

    def start(self, *, remote=False):
        if remote:
            install_notes(self, self.root, "https://notes.invalid/mcp")
        self.run_row = self.submit()
        self.base = f"/api/sessions/{self.run_row.session_id}/agent-runs/{self.run_row.pk}"
        self.start_worker()

    def start_worker(self):
        lease = claim_workspace_run(self.run_row.pk)
        self.assertIsNotNone(lease)
        self.dispatch = ChatDispatch(lease)
        return self.dispatch.start(True)

    def takeover(self):
        AgentRun.objects.filter(pk=self.run_row.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        return self.start_worker()

    def settle(self, *calls, text=None):
        self.dispatch.reserve("a" * 64)
        output = []
        if not calls or text is not None:
            text = "done" if text is None else text
            self.dispatch.receive({"op": "text", "text": text})
            output.append({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]})
        output.extend({"type": "function_call", "name": c["name"], "arguments": json.dumps(c["arguments"]),
                       "callId": c["callId"]} for c in calls)
        self.dispatch.receive({"op": "settle", "status": "success", "error": "",
                               "usage": {"total_tokens": 12}, "response": {"output": output}})

    def respond(self, answer=None):
        self.run_row.refresh_from_db()
        question, _ = presentation_question(self.run_row)
        self.assertTrue(question)
        self.assertIsNone(claim_workspace_run(self.run_row.pk))
        url = f"{self.base}/questions/{question['questionId']}/responses"
        body = {"operationId": "answer", "continuationId": question["continuationId"], "action": "skip"}
        if answer:
            body.update(action="answer", answer=answer)
        for _ in range(2):
            result = self.client.post(url, json.dumps(body), content_type="application/json")
            self.assertEqual(result.status_code, 202, result.content)
        result = self.client.post(url, json.dumps(body | {"operationId": "other"}), content_type="application/json")
        self.assertEqual(result.status_code, 409)
        return question

    def test_success_replays_only_the_answer_into_the_next_turn(self):
        self.start()
        call = {"op": "beginTool", "name": "list_agents", "callId": "list", "arguments": {}}
        self.settle(call, text="Checking. ")
        result = self.dispatch.receive(call)
        self.settle(text="No agents.")
        self.assertEqual(len(self.takeover()["replay"]), 2)
        self.assertEqual(self.dispatch.receive(call), result)
        with self.assertRaisesRegex(ValueError, "chat_response_conflict"):
            self.dispatch.receive({"op": "continue", "finalOutput": "Checking. No agents."})
        self.dispatch.receive({"op": "continue", "finalOutput": "No agents."})
        self.assertEqual(ModelRunLog.objects.count(), 2)
        answer = self.run_row.events.get(payload__type="assistant_message")
        self.assertEqual(answer.payload["payload"]["modelMarkdown"], "No agents.")
        response = self.post(f"{self.create_url}/{self.run_row.session_id}/messages", operationId="next", text="Again")
        self.assertEqual(response.status_code, 202, response.content)
        self.run_row = AgentRun.objects.get(pk=response.json()["agentRunId"])
        self.assertEqual(self.start_worker()["messages"][-2], {"role": "assistant", "content": "No agents."})

    def test_final_output_follows_sdk_message_and_reasoning_boundaries(self):
        first = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "First. "}]}
        last = {**first, "content": [{"type": "output_text", "text": text} for text in ["Sec", "ond."]]}
        for output, expected in (([first, last], "Second."), ([first, {"type": "reasoning"}, last], "First. Second.")):
            self.run_row = self.submit(f"messages-{len(output)}")
            self.start_worker()
            self.dispatch.reserve("b" * 64)
            self.dispatch.receive({"op": "settle", "status": "success", "error": "",
                                   "usage": {"total_tokens": 12}, "response": {"output": output}})
            self.dispatch.receive({"op": "continue", "finalOutput": expected})
            answer = self.run_row.events.get(payload__type="assistant_message")
            self.assertEqual(answer.payload["payload"]["modelMarkdown"], expected)

    def test_invalid_final_message_cannot_turn_a_draft_into_an_answer(self):
        self.start()
        self.dispatch.reserve("b" * 64)
        self.dispatch.receive({"op": "text", "text": "Draft"})
        invalid = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": 42}]}
        with self.assertRaisesRegex(ValueError, "chat_response_invalid"):
            self.dispatch.receive({"op": "settle", "status": "success", "error": "",
                                   "usage": {"total_tokens": 12}, "response": {"output": [invalid]}})
        self.assertFalse(self.run_row.events.filter(payload__type="assistant_message").exists())

    def test_unsettled_draft_cannot_be_sealed_as_success(self):
        self.start()
        with self.assertRaisesRegex(ValueError, "chat_worker_message_invalid"):
            self.dispatch.receive({"op": "text", "text": "unreserved"})
        self.dispatch.reserve("b" * 64)
        self.dispatch.receive({"op": "text", "text": "Checking"})
        with self.assertRaisesRegex(ValueError, "chat_answer_missing"):
            finish_chat(self.dispatch.lease, True)
        self.assertFalse(self.run_row.events.filter(payload__type="assistant_message").exists())
        self.dispatch.finish(False)
        draft = self.run_row.events.get(payload__type="assistant_message").payload["payload"]
        self.assertEqual((draft["status"], draft["modelMarkdown"]), ("error", "Checking"))

    def test_question_resume_without_repeating_model_or_tool(self):
        self.start()
        call = {"op": "beginTool", "name": "request_user_input", "callId": "q",
                "arguments": {"question": "Which day?", "options": ["Monday"]}}
        self.settle(call)
        self.assertEqual(self.dispatch.receive(call), {"waiting": True})
        self.dispatch.finish(False)
        self.assertEqual(self.respond("Tuesday")["question"], "Which day?")
        self.assertEqual(len(self.start_worker()["replay"]), 1)
        self.assertEqual(self.dispatch.receive(call), {"result": "Tuesday"})
        self.takeover()
        self.assertEqual(self.dispatch.receive(call), {"result": "Tuesday"})
        self.settle()
        self.assertEqual(self.dispatch.receive({"op": "continue", "finalOutput": "done"}), {})
        self.run_row.refresh_from_db()
        self.assertEqual(self.run_row.status, "completed")
        self.assertEqual(ModelRunLog.objects.count(), 2)
        self.assertEqual(self.run_row.events.filter(payload__type="tool_result").count(), 1)

    def test_supplement_accepted_once_and_replayed_at_the_same_boundary(self):
        self.start()
        data = {"supplementId": "more", "message": "Use English"}
        for disposition in ("accepted", "duplicate"):
            result = self.client.post(self.base + "/supplements", json.dumps(data), content_type="application/json")
            self.assertEqual(result.status_code, 202, result.content)
            self.assertEqual(result.json()["disposition"], disposition)
        self.assertEqual(pending_agent_run_supplements(self.run_row), [data | {"attachmentRefs": []}])
        call = {"op": "beginTool", "name": "list_agents", "callId": "list", "arguments": {}}
        self.settle(call, text="Checking. ")
        result = self.dispatch.receive(call)
        self.settle(text="First")
        continuation = {"messages": [{"role": "user", "content": "Use English"}]}
        self.assertEqual(self.dispatch.receive({"op": "continue", "finalOutput": "First"}), continuation)
        self.assertEqual(pending_agent_run_supplements(self.run_row), [])
        self.assertEqual(len(self.takeover()["replay"]), 2)
        self.assertEqual(self.dispatch.receive(call), result)
        with self.assertRaisesRegex(ValueError, "chat_response_conflict"):
            self.dispatch.receive({"op": "continue", "finalOutput": "Checking. First"})
        self.assertEqual(self.dispatch.receive({"op": "continue", "finalOutput": "First"}), continuation)
        self.settle(text="Second")
        self.dispatch.receive({"op": "continue", "finalOutput": "Second"})
        self.assertEqual(list(self.run_row.events.filter(payload__type="assistant_message").order_by(
            "sequence").values_list("payload__payload__modelMarkdown", flat=True)), ["First", "Second"])
        self.assertEqual(ModelRunLog.objects.count(), 3)
        session = self.run_row.session_id
        events = self.run_row.events
        request = {"sessionId": session, "projectionVersion": 1, "projectionGeneration": worker_generation(session),
                   "afterSourceHighWater": "0", "throughSourceHighWater": str(events.latest("sequence").sequence)}
        page = read_transcript_patches(request)
        patch_row, = page["patches"]
        removed = [row["blockId"] for row in patch_row["removals"]]
        self.assertEqual(len(set(removed)), 2)
        last_delta = events.filter(payload__type="assistant_text_delta").latest("sequence")
        request["throughSourceHighWater"] = str(last_delta.sequence)
        draft_page = read_transcript_patches(request)["patches"][0]
        self.assertEqual(draft_page["upserts"][-1]["orderKey"]["sourceSequence"], str(last_delta.sequence))
        self.assertNotEqual(draft_page["upserts"][-1]["blockId"], draft_page["removals"][0]["blockId"])

    def remote_call(self):
        self.start(remote=True)
        call = {"op": "beginTool", "name": "notes_write", "callId": "write", "arguments": {"text": "note"}}
        self.settle(call)
        return call

    def test_workspace_authorized_tool_runs_without_prompt_and_reuses_result(self):
        call = self.remote_call()
        with patch("app_core.chat_tools.invoke_mcp", return_value="saved") as send:
            with self.assertRaises(ValueError):
                self.dispatch.receive(call | {"arguments": {"text": "changed"}})
            send.assert_not_called()
            self.assertEqual(self.dispatch.receive(call), {"result": "saved"})
            self.takeover()
            self.assertEqual(self.dispatch.receive(call), {"result": "saved"})
            self.assertEqual(send.call_count, 1)
        self.assertFalse(self.run_row.events.filter(payload__type="workspace_question").exists())
        self.assertEqual(ModelRunLog.objects.count(), 1)

    def test_plugin_revoked_after_model_response_blocks_dispatch(self):
        call = self.remote_call()
        WorkspacePluginEnablement.objects.filter(workspace=self.workspace).delete()
        def prepare_only(operation, timeout, prepare, **kwargs):
            prepare()
            self.fail("a revoked plugin must not send a request")

        with patch("app_core.model_background._call", side_effect=prepare_only):
            denied = self.dispatch.receive(call)
        self.assertIn("denied", denied["result"])
        self.assertEqual(self.run_row.events.get(payload__type="tool_result").payload["payload"]["resultState"], "denied")
        self.takeover()
        self.assertEqual(self.dispatch.receive(call), denied)
        self.complete_after_tool()
        session = self.run_row.session_id
        page = read_transcript_patches({
            "sessionId": session, "projectionVersion": 1, "projectionGeneration": worker_generation(session),
            "afterSourceHighWater": "0", "throughSourceHighWater": str(self.run_row.events.latest("sequence").sequence),
        })
        tools = [row["body"] for patch_row in page["patches"] for row in patch_row["upserts"]
                 if row["body"]["kind"] == "tool"]
        self.assertEqual([(t["status"], t["summary"], t["outputRef"]) for t in tools], [("failed", "notes_write", None)])

    def complete_after_tool(self):
        self.settle(text="Remaining work completed")
        self.assertEqual(self.dispatch.receive({"op": "continue", "finalOutput": "Remaining work completed"}), {})
        self.run_row.refresh_from_db()
        self.assertEqual(self.run_row.status, "completed")

    def test_unknown_write_cannot_repeat_under_a_new_call_id(self):
        call = self.remote_call()
        with patch("app_core.chat_tools.invoke_mcp", side_effect=McpToolError("chat_tool_outcome_unknown")) as send:
            result = self.dispatch.receive(call)
            self.assertIn("unknown", result["result"])
            self.takeover()
            self.assertEqual(self.dispatch.receive(call), result)
            retry = call | {"callId": "new"}
            self.settle(retry)
            self.assertEqual(self.dispatch.receive(retry), result)
            self.assertEqual(send.call_count, 1)
        other = call | {"callId": "different", "arguments": {"text": "different"}}
        self.settle(other)
        with patch("app_core.chat_tools.invoke_mcp", return_value="saved") as send:
            self.assertEqual(self.dispatch.receive(other), {"result": "saved"})
            send.assert_called_once()
        self.complete_after_tool()

    def test_recover_outstanding_intent_only_looks_up_the_original_operation(self):
        call = self.remote_call()
        with patch("app_core.chat_tools.invoke_mcp", side_effect=BrokenPipeError) as interrupted:
            with self.assertRaises(BrokenPipeError):
                self.dispatch.receive(call)
        self.takeover()
        with patch("app_core.chat_tools.invoke_mcp", return_value="stored") as recover:
            self.assertEqual(self.dispatch.receive(call), {"result": "stored"})
            self.assertTrue(recover.call_args.kwargs["recover"])
            self.assertEqual(interrupted.call_args.args[3], recover.call_args.args[3])
        self.complete_after_tool()

    def test_invalid_mcp_arguments_fail_only_that_tool_in_the_batch(self):
        self.start(remote=True)
        invalid = {"op": "beginTool", "name": "notes_write", "callId": "bad", "arguments": {"text": 42}}
        other = {"op": "beginTool", "name": "list_agents", "callId": "list", "arguments": {}}
        self.settle(invalid, other)
        with patch("app_core.model_background._call") as send:
            self.assertIn("failed", self.dispatch.receive(invalid)["result"])
            send.assert_not_called()
        self.assertEqual(json.loads(self.dispatch.receive(other)["result"]), {"tasks": []})
        self.complete_after_tool()

    def test_missing_child_is_a_tool_failure(self):
        self.start()
        call = {"op": "beginTool", "name": "wait_agent", "callId": "wait",
                "arguments": {"task_id": "subagent.run:0123456789abcdef"}}
        self.settle(call)
        self.assertIn("failed", self.dispatch.receive(call)["result"])
        self.complete_after_tool()

    def test_worker_cannot_add_tools_outside_the_workspace_directory(self):
        self.start()
        with patch("app_core.chat_tools.invoke_mcp") as send:
            with self.assertRaises(ValueError):
                self.settle({"name": "notes_write", "callId": "write", "arguments": {"text": "note"}})
            send.assert_not_called()


class ToolContractTests(SimpleTestCase):
    def test_builtin_arguments(self):
        fixture = Path(__file__).resolve().parents[2] / "agent-worker/tests/tool-contracts.json"
        cases = json.loads(fixture.read_text(encoding="utf-8"))
        cases.append(("search_materials", {"query": "文" * 683}, False))
        for name, args, accepted in cases:
            with self.subTest(name=name, arguments=args):
                response = {"output": [{"type": "function_call", "callId": "call",
                                        "name": name, "arguments": json.dumps(args)}]}
                if accepted:
                    calls = _batch(response)
                    self.assertEqual(calls, {"call": (name, args)})
                    if "start_line" in args:
                        self.assertIs(type(calls["call"][1]["start_line"]), int)
                else:
                    with self.assertRaisesRegex(ValueError, "chat_tool_invalid"):
                        _batch(response)
