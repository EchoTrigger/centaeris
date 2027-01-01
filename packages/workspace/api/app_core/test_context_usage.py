"""Read only delivered main prompts through the Session endpoint."""
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.test import SimpleTestCase, TransactionTestCase, override_settings

from .chat_children import _claim, child_tool
from .chat_dispatch import ChatDispatch
from .model_quota_dispatch import model_settlement
from .models import ModelRunLog, WorkspaceMembership
from .presentation_changes import drain_pending_changes, read_presentation_versions
from .test_chat_compaction import success
from .test_chat_mcp import install_notes
from .test_quota_dispatch import create_model
from .test_workspace_run_lease import WebRunFixture
from .workspace_chat import append_locked
from .workspace_run_lease import claim_workspace_run, guard_workspace_run


class SessionContextUsageTests(WebRunFixture, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        self.model = create_model(self.workspace)

    def start(self):
        self.row = self.submit()
        self.url = f"/api/sessions/{self.row.session_id}/context-usage"
        self.dispatch = ChatDispatch(claim_workspace_run(self.row.pk))
        return self.dispatch.start(True)

    def read(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(response.json()["sessionId"], self.row.session_id)
        return response.json()["contextUsage"]

    def revision(self):
        drain_pending_changes()
        return read_presentation_versions(self.workspace.pk, self.row.session_id)["context"]

    def test_delivery_refreshes_once_per_prompt_without_changing_charges(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(PLUGIN_CATALOG_ROOT=root, WORKSPACE_LOCAL_ROOT=str(root)))
        install_notes(self, root, "https://notes.invalid/mcp")
        start = self.start()
        self.assertEqual({item["name"] for item in start["workspaceTools"]}, {"notes_write", "exec_command"})
        self.assertIsNone(self.read())
        initial = self.revision()
        estimate = {"systemPromptTokens": 17, "messageTokens": 53, "systemToolTokens": 31,
                    "workspaceTools": [{"name": "exec_command", "tokens": 5}, {"name": "notes_write", "tokens": 19}]}
        first = success("private")
        first["response"]["output"] = [{"type": "function_call", "callId": "word", "name": "count_words",
                                         "arguments": '{"text":"a"}'}]
        first.update(contextEstimate=estimate, usage={"prompt_tokens": 98, "total_tokens": 101})
        self.dispatch.reserve("a" * 64)
        self.assertIsNone(self.read())

        @contextmanager
        def lose_ack(attempt, **kwargs):
            with model_settlement(attempt, **kwargs) as receipt:
                yield receipt
            if self.revision() == initial + 1 and not lost:
                lost.append(attempt.id)
                raise ValueError("model_quota_unavailable")

        lost = []
        with patch("app_core.chat_dispatch.model_settlement", lose_ack):
            self.dispatch.receive(first)
        self.assertEqual(lost, [ModelRunLog.objects.get().pk])
        self.assertEqual(self.revision(), initial + 1)
        self.assertEqual(self.read(), {
            "usedTokens": 98, "maxContextTokens": self.model.contextTokens,
            "breakdown": {"messageTokens": 53, "systemPromptTokens": 17, "systemToolTokens": 36,
                          "mcpToolTokens": 19, "mcpTools": [{"providerId": "notes", "name": "notes_write", "tokens": 19}]},
        })
        self.dispatch.receive({"op": "beginTool", "callId": "word", "name": "count_words", "arguments": {"text": "a"}})
        self.dispatch.reserve("b" * 64)
        self.dispatch.receive(success("done") | {"usage": {"prompt_tokens": 0, "total_tokens": 2},
                                                 "contextEstimate": {**estimate, "messageTokens": 75}})
        self.assertEqual(self.revision(), initial + 2)
        latest = self.read()
        self.assertEqual(latest["usedTokens"], 0)
        self.assertEqual(latest["breakdown"]["messageTokens"], 75)
        self.dispatch.finish(True)
        self.assertEqual(sorted(ModelRunLog.objects.values_list("totalTokens", flat=True)), [2, 101])
        self.model.contextTokens *= 2
        self.model.save()
        self.assertEqual(self.read(), latest)
        WorkspaceMembership.objects.filter(pk=self.row.membership_ref).delete()
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.workspace.members.add(self.user)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(self.url).status_code, 401)

    def test_missing_input_stays_unknown_after_child_summary_and_failure(self):
        self.start()
        self.dispatch.reserve("a" * 64)
        self.dispatch.receive(success("done"))
        expected = {"usedTokens": None, "maxContextTokens": self.model.contextTokens, "breakdown": None}
        self.assertEqual(self.read(), expected)
        self.dispatch.finish(True)
        response = self.post(f"{self.create_url}/{self.row.session_id}/messages", operationId="next")
        self.assertEqual(response.status_code, 202, response.content)
        dispatch = ChatDispatch(claim_workspace_run(response.json()["agentRunId"]))
        dispatch.start(True)
        before = self.revision()
        child_tool(dispatch.lease, "task", "spawn_agent", {"description": "Summarize", "prompt": "Report"})
        child = _claim()
        child.start(False)
        child.receive({"op": "reserve", "fingerprint": "b" * 64})
        child.receive(success("child") | {"usage": {"prompt_tokens": 100, "total_tokens": 120}})
        dispatch.reserve("c" * 64, summary_through=2)
        dispatch.receive(success("summary") | {"usage": {"prompt_tokens": 200, "total_tokens": 220}})
        dispatch.reserve("d" * 64)
        dispatch.receive({"op": "settle", "status": "error", "error": "provider_response_invalid",
                          "usage": {"prompt_tokens": 300, "total_tokens": 320}})
        self.assertEqual(self.revision(), before)
        self.assertEqual(self.read(), expected)
        dispatch.finish(False)
        self.assertEqual(self.read(), expected)

    def test_older_delivery_never_borrows_a_live_window_or_another_runs_usage(self):
        self.start()
        with guard_workspace_run(self.dispatch.lease) as run:
            append_locked(run, ("model_request_started", {"purpose": "main", "contextTokenEstimate": 999}))
            self.assertIsNone(self.read())
            receipt = ModelRunLog.objects.create(agentRunId=run.pk, workspaceId=run.workspace_id, userId=run.user_id,
                                                 modelConfig=run.modelConfig, status="success", promptTokens=77)
            append_locked(run, ("model_response", {"attemptId": receipt.pk, "response": {"output": []}}))
        self.assertEqual(self.read(), {"usedTokens": 77, "maxContextTokens": None, "breakdown": None})
        ModelRunLog.objects.filter(pk=receipt.pk).update(agentRunId="other")
        denied = self.client.get(self.url)
        self.assertEqual(denied.status_code, 409)
        self.assertEqual(denied.json(), {"error": "session_context_usage_invalid"})

    def test_estimate_rejects_unbound_tools_and_extra_data(self):
        self.start()
        self.dispatch.reserve("a" * 64)
        estimate = {"systemPromptTokens": 0, "messageTokens": 7, "systemToolTokens": 4, "workspaceTools": []}
        for fields in ({"workspaceTools": [{"name": "fake", "tokens": 1}]}, {"messageTokens": True},
                       {"prompt": "private"}, {"systemToolTokens": -1}):
            with self.assertRaisesRegex(ValueError, "chat_worker_message_invalid"):
                self.dispatch.receive(success("done") | {"contextEstimate": estimate | fields})
        self.assertIsNone(self.read())


class SessionContextUsageOpenApiTests(SimpleTestCase):
    def test_context_contract(self):
        from api.ninja_api import api

        schema = api.get_openapi_schema()
        operation = schema["paths"]["/api/sessions/{session_id}/context-usage"]["get"]
        responses = {str(code): value["content"]["application/json"]["schema"]["$ref"]
                     for code, value in operation["responses"].items()}
        self.assertTrue(responses["200"].endswith("/SessionContextUsageEnvelope"))
        for code in ("401", "404", "409"):
            self.assertTrue(responses[code].endswith("/ErrorResponse"))
        definitions = schema["components"]["schemas"]
        usage = definitions["ContextUsageResponse"]["properties"]
        self.assertEqual(set(usage), {"usedTokens", "maxContextTokens", "breakdown"})
        for field in usage.values():
            self.assertIn({"type": "null"}, field["anyOf"])
        self.assertEqual(set(definitions["ContextTokenBreakdownResponse"]["properties"]),
                         {"systemPromptTokens", "systemToolTokens", "mcpToolTokens", "messageTokens", "mcpTools"})
