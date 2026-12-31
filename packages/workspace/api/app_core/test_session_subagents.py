"""The root Session authorizes durable child Agent presentation reads."""
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from jsonschema import Draft202012Validator

from api.ninja_api import api

from .models import AgentRun, ChatChild, ModelConfig, Workspace
from .testing import create_session


class SessionSubagentReadTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="subagent-owner")
        self.workspace = Workspace.objects.create(name="Child Agents", createdBy=self.owner)
        self.workspace.members.add(self.owner)
        self.session = create_session(workspace=self.workspace, owner=self.owner)
        parent = AgentRun.objects.create(workspace=self.workspace, session=self.session, user=self.owner,
            modelConfig=ModelConfig.objects.create(displayName="Model"), prompt="parent",
            allocation_state="neverAllocated", status="completed")
        child = ChatChild.objects.create(id="subagent.run:child", parent=parent, call_id="call-agent",
            agent_id="runtime-child", description="Read source", prompt="Inspect README.md",
            status="succeeded", result="Read complete", route_digest="a" * 64)
        self.client.force_login(self.owner)
        self.url = f"/api/sessions/{self.session.id}/subagents"
        self.agent = {
            "runtimeJobId": "subagent.run:child", "callId": "call-agent",
            "childSessionId": "runtime-child", "parentAgentRunId": parent.pk,
            "parentTurnId": parent.turn_id, "description": "Read source",
            "prompt": "Inspect README.md", "status": "succeeded",
            "createdAtMs": int(child.created_at.timestamp() * 1000),
            "updatedAtMs": int(child.updated_at.timestamp() * 1000),
        }
        self.list_receipt = {
            "schema": "workspace.session.subagents.v1", "sessionId": self.session.id,
            "agents": [self.agent],
        }

    def _assert_response_contract(self, response, *, detail=False):
        schema = api.get_openapi_schema()
        path = "/api/sessions/{session_id}/subagents"
        if detail:
            path += "/{runtime_job_id}"
        operation = schema["paths"][path]["get"]
        responses = {str(code): value for code, value in operation["responses"].items()}
        for status in ("200", "400", "401", "404", "503"):
            self.assertIn("application/json", responses[status]["content"])
        payload_schema = responses[str(response.status_code)]["content"]["application/json"]["schema"]
        Draft202012Validator({**payload_schema, "components": schema["components"]}).validate(response.json())
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_history_list_is_scoped_by_parent_owner_and_workspace(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), self.list_receipt)
        self._assert_response_contract(response)

    def test_child_content_uses_job_identity_without_a_platform_child_session(self):
        response = self.client.get(self.url + "/subagent.run%3Achild")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["agent"], self.agent)
        self.assertEqual([(m["role"], m["content"]) for m in response.json()["messages"]],
                         [("user", "Inspect README.md"), ("assistant", "Read complete")])
        self._assert_response_contract(response, detail=True)

    def test_membership_revocation_and_other_owner_cannot_read_child_content(self):
        with patch("app_core.session_subagents._worker_children") as runtime:
            self.workspace.members.remove(self.owner)
            self.assertEqual(self.client.get(self.url).status_code, 404)
            self.workspace.members.add(self.owner)
            stranger = User.objects.create_user(username="subagent-stranger")
            self.workspace.members.add(stranger)
            self.client.force_login(stranger)
            self.assertEqual(self.client.get(self.url + "/subagent.run%3Achild").status_code, 404)
            runtime.assert_not_called()

    def test_purged_parent_never_reads_child(self):
        self.session.status = "deleted"
        self.session.deletedAt = timezone.now()
        self.session.purgedAt = timezone.now()
        self.session.save(update_fields=["status", "deletedAt", "purgedAt"])
        with patch("app_core.session_subagents._worker_children") as runtime:
            self.assertEqual(self.client.get(self.url).status_code, 404)
            runtime.assert_not_called()

    def test_invalid_child_receipts_fail_closed(self):
        for change in (
            {"sessionId": "another-parent"}, {"unexpected": True},
            {"schema": "workspace.session.subagents.v0"},
            {"agents": [{**self.agent, "status": "completed"}]},
        ):
            with self.subTest(change=change), patch("app_core.session_subagents._worker_children",
                return_value={**self.list_receipt, **change}):
                response = self.client.get(self.url)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json(), {"error": "session_subagent_unavailable"})
                self._assert_response_contract(response)

    def test_missing_job_and_unavailable_history_are_not_successful_empty_results(self):
        for error, status in (
            (LookupError("session_subagent_not_found"), 404),
            (RuntimeError("session_subagent_unavailable"), 503),
        ):
            with self.subTest(status=status), patch("app_core.session_subagents._worker_children", side_effect=error):
                response = self.client.get(self.url + "/subagent.run%3Achild")
                self.assertEqual(response.status_code, status)
                self._assert_response_contract(response, detail=True)

    def test_query_cannot_select_an_arbitrary_child(self):
        with patch("app_core.session_subagents._worker_children") as runtime:
            response = self.client.get(self.url, {"childSessionId": "other-child"})
            self.assertEqual(response.status_code, 400)
            self._assert_response_contract(response)
            runtime.assert_not_called()
