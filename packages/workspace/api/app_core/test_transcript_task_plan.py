from django.test import SimpleTestCase, TestCase

from .session_record_test_fixtures import SessionRecordFixture


class TranscriptTaskPlanTests(SessionRecordFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.run = self.message_run(self.session)
        self.commit(self.run, "user_message", {"modelMarkdown": "Inspect"})
        self.url = f"/api/sessions/{self.session.id}/transcript/turn-metadata"

    def publish(self, status="in_progress", *, call_id="plan", provider="centaeris.builtin", result="successWithOutput"):
        plan = {"plan": [{"step": "Inspect", "status": status}]}
        identity = {"toolName": "update_plan", "callId": call_id}
        call = self.commit(self.run, "tool_call", {**identity, "providerId": provider, "normalizedInput": plan})
        self.commit(self.run, "tool_result", {
            **identity, "resultState": result, "modelContent": "private tool output",
            "operations": [{**identity, "resultState": result, "taskPlan": plan}],
        })
        return {"taskPlan": plan, "sourceSequence": str(call.sequence),
                "agentRunId": self.run.id, "latestUserSequence": "1"}

    def metadata(self, sequence=1):
        response = self.client.get(self.url, {"sequence": sequence})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertNotIn(b"private tool output", response.content)
        return response.json()

    def test_paged_turn_restores_latest_success_across_supplement_stop_and_next_turn(self):
        self.assertNotIn("lastTaskPlan", self.metadata())
        expected = self.publish()
        self.assertEqual(self.metadata()["lastTaskPlan"], expected)
        self.publish("completed", call_id="rejected", result="failed")
        supplement = self.commit(self.run, "turn_supplement", {"messageId": "supplement"})
        expected["latestUserSequence"] = str(supplement.sequence)
        self.assertEqual(self.metadata(supplement.sequence)["lastTaskPlan"], expected)
        self.commit(self.run, "agent_run_interrupted", {"reasonType": "cancelled"})
        self.run.status = "cancelled"
        self.run.save(update_fields=["status"])
        self.run = self.message_run(self.session)
        user = self.commit(self.run, "user_message", {"modelMarkdown": "Continue"})
        expected["latestUserSequence"] = str(user.sequence)
        self.assertEqual(self.metadata(user.sequence)["lastTaskPlan"], expected)
        replacement = self.publish(call_id="new")
        replacement["latestUserSequence"] = str(user.sequence)
        self.assertEqual(self.metadata(user.sequence)["lastTaskPlan"], replacement)

    def test_complete_list_is_retired_with_the_final_answer(self):
        expected = self.publish("completed")
        self.assertEqual(self.metadata()["lastTaskPlan"], expected)
        self.commit(self.run, "assistant_message", {"status": "done", "modelMarkdown": "Done"})
        self.commit(self.run, "agent_run_completed", {"doneReason": "finalized"})
        self.assertNotIn("lastTaskPlan", self.metadata())

    def test_another_provider_cannot_supply_a_checklist(self):
        self.publish(provider="plugin")
        self.assertNotIn("lastTaskPlan", self.metadata())

    def test_invalid_status_is_not_rendered_as_an_active_step(self):
        self.publish("inProgress")
        response = self.client.get(self.url, {"sequence": 1})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"error": "transcript_task_plan_invalid"})

    def test_only_session_owner_with_current_membership_can_view_plan(self):
        self.publish()
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url, {"sequence": 1}).status_code, 404)
        self.client.force_login(self.user)
        self.membership.delete()
        self.assertEqual(self.client.get(self.url, {"sequence": 1}).status_code, 404)


class TranscriptTaskPlanOpenApiTests(SimpleTestCase):
    def test_plan_is_optional_and_has_a_closed_step_contract(self):
        from api.ninja_api import api

        schema = api.get_openapi_schema()
        definitions = schema["components"]["schemas"]
        metadata = definitions["TranscriptTurnMetadataResponse"]
        self.assertIn("lastTaskPlan", metadata["properties"])
        self.assertNotIn("lastTaskPlan", metadata["required"])
        self.assertEqual(set(definitions["LastTranscriptTaskPlan"]["required"]),
                         {"taskPlan", "agentRunId", "sourceSequence", "latestUserSequence"})
        step = definitions["TranscriptTaskStep"]
        self.assertIs(step["additionalProperties"], False)
        self.assertEqual(step["properties"]["status"]["enum"], ["pending", "in_progress", "completed"])
