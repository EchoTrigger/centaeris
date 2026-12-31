"""From a Web upload to the published link on a resumed conversation."""
from datetime import timedelta
import json
from unittest.mock import patch

from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from .artifact_publish import ArtifactPublishError
from .chat_dispatch import ChatDispatch
from .models import AgentRun, ArtifactPublication, ModelRunLog, UserLibraryObject
from .session_event import published_artifact_links
from .test_input_publication import DATA, InputPublicationFixture
from .test_supplement_inputs import image
from .tests import streaming_response_bytes
from .workspace_chat import append_locked
from .workspace_run_lease import (
    WorkspaceLeaseLost, cancel_workspace_run, claim_workspace_run, guard_workspace_run, renew_workspace_run,
)


@override_settings(WORKSPACE_EXECUTOR="worker")
class FileDeliveryTests(InputPublicationFixture, TransactionTestCase):
    serialized_rollback = True

    def start(self):
        self.dispatch = ChatDispatch(self.lease)
        request = self.dispatch.start(True)
        self.assertIn(f"data.bin (input_ref: {self.ref})", request["messages"][-1]["content"])
        return request

    def request_copy(self, ref):
        self.start()
        call = {"op": "beginTool", "callId": "publish", "name": "publish_artifact", "arguments": {"input_ref": ref}}
        self.settle({"type": "function_call", "callId": call["callId"], "name": call["name"],
                     "arguments": json.dumps(call["arguments"])})
        return call

    def settle(self, output):
        self.dispatch.reserve("a" * 64)
        if output["type"] == "message":
            self.dispatch.receive({"op": "text", "text": "done"})
        self.dispatch.receive({"op": "settle", "status": "success", "error": "",
                               "usage": {"total_tokens": 12}, "response": {"output": [output]}})

    def resume(self):
        AgentRun.objects.filter(pk=self.run_row.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        self.lease = claim_workspace_run(self.run_row.pk)
        self.assertEqual(len(self.start()["replay"]), 1)

    def finish(self, *, attempts=2):
        self.settle({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]})
        self.dispatch.receive({"op": "continue", "finalOutput": "done"})
        self.run_row.refresh_from_db()
        self.assertEqual(self.run_row.status, "completed")
        self.assertEqual(ModelRunLog.objects.count(), attempts)

    @patch("urllib.request.urlopen", side_effect=AssertionError("unexpected Runtime purge"))
    def test_resume_redelivers_one_link_and_local_erasure_keeps_the_library_copy(self, runtime):
        call = self.request_copy(self.ref)
        receipt = self.dispatch.receive(call)
        self.assertIn("published", receipt["result"])
        self.resume()
        self.assertEqual(self.dispatch.receive(call), receipt)
        self.finish()
        events = self.run_row.events
        self.assertEqual(events.filter(payload__type="artifact_published").count(), 1)
        link, = published_artifact_links(self.run_row)
        response = self.client.get(link["downloadUrl"])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(streaming_response_bytes(response), DATA)
        url = f"/api/sessions/{self.run_row.session_id}"
        self.assertEqual(self.client.delete(url).status_code, 200)
        self.assertEqual(self.client.get(link["downloadUrl"]).status_code, 404)
        self.assertEqual(list(events.values_list("payload__type", flat=True)), ["agent_run_completed"])
        self.assertEqual(ArtifactPublication.objects.get().status, "published")
        self.assertEqual((self.root / UserLibraryObject.objects.get(objectKind="savedArtifact").storageKey).read_bytes(),
                         DATA)
        runtime.assert_not_called()

    def test_unknown_acknowledgement_keeps_same_call_recoverable(self):
        call = self.request_copy(self.ref)
        with patch("app_core.chat_tools.publish_input_artifact",
                   side_effect=ArtifactPublishError("artifact_storage_write_unresolved", 500)):
            self.assertIn("unknown", self.dispatch.receive(call)["result"])
        self.resume()
        self.assertIn("published", self.dispatch.receive(call)["result"])
        self.finish()
        self.assertEqual(len(published_artifact_links(self.run_row)), 1)

    def test_distinct_calls_for_the_same_file_keep_both_receipts_but_one_card(self):
        call = self.request_copy(self.ref)
        self.assertIn("published", self.dispatch.receive(call)["result"])
        self.settle({"type": "function_call", "callId": "second", "name": call["name"],
                     "arguments": json.dumps(call["arguments"])})
        self.assertIn("published", self.dispatch.receive({**call, "callId": "second"})["result"])
        self.finish(attempts=3)
        self.assertEqual(ArtifactPublication.objects.count(), 2)
        self.assertEqual(len(published_artifact_links(self.run_row)), 1)

    def test_supplement_image_has_a_reference_and_verified_bytes(self):
        self.start()
        base = f"/api/sessions/{self.run_row.session_id}"
        upload = self.client.post(base + "/uploads", {"files": image()})
        ref = upload.json()["assets"][0]["id"]
        response = self.client.post(base + f"/agent-runs/{self.run_row.pk}/supplements", {
            "supplementId": "more", "message": "copy this", "attachmentRefs": [ref],
        }, content_type="application/json")
        self.assertEqual(response.status_code, 202, response.content)
        self.settle({"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "done"}]})
        message, = self.dispatch.receive({"op": "continue", "finalOutput": "done"})["messages"]
        self.assertIn(f"image.png (input_ref: {ref})", message["content"])
        self.assertTrue(message["images"][0].startswith("data:image/png;base64,"))

    def test_forged_reference_is_denied_without_ending_chat(self):
        call = self.request_copy("not-selected")
        self.assertIn("denied", self.dispatch.receive(call)["result"])
        self.finish()
        self.assertEqual(published_artifact_links(self.run_row), [])
        self.assertFalse(self.store.objects)

    def test_deletion_fences_the_claim_even_before_the_first_tool_reply(self):
        call = self.request_copy(self.ref)
        self.assertEqual(self.client.delete(f"/api/sessions/{self.run_row.session_id}").status_code, 200)
        with self.assertRaises(WorkspaceLeaseLost):
            self.dispatch.receive(call)
        with self.assertRaises(WorkspaceLeaseLost):
            renew_workspace_run(self.lease)
        self.assertFalse(self.store.objects)
        self.run_row.refresh_from_db()
        self.assertEqual(self.run_row.status, "cancelled")
        self.assertEqual(self.run_row.prompt, "")
        self.assertIsNotNone(self.run_row.session.purgedAt)

    def test_prior_supplement_reopens_from_the_accepted_continuation_on_page_and_patch(self):
        self.start()
        with guard_workspace_run(self.lease) as run:
            append_locked(run, ("workspace_supplement", {
                "supplementId": "more", "message": "extra", "attachments": run.authorization.payload["assetRefs"],
            }), ("workspace_continue", {"attemptId": "first", "supplementIds": ["more"]}), ("user_message", {
                "messageId": "message:first:user:0", "text": "extra", "attachments": [self.ref],
            }))
        url = f"/api/sessions/{self.run_row.session_id}/transcript"
        page = self.client.get(url).json()
        self.assertEqual(page["blocks"][-1]["body"]["attachmentRefs"], [self.ref])
        patches = self.client.get(url + "/patches", {
            "afterSourceHighWater": "0", "projectionGeneration": page["projectionGeneration"],
        }).json()
        self.assertEqual(patches["patches"][0]["upserts"], page["blocks"])

    def test_unknown_directory_cannot_be_erased_locally(self):
        session = self.run_row.session
        cancel_workspace_run(self.run_row)
        session.workspaceBaselineKnown = False
        session.save(update_fields=["workspaceBaselineKnown"])
        with patch("urllib.request.urlopen", side_effect=AssertionError("unexpected network")) as runtime:
            response = self.client.delete(f"/api/sessions/{session.pk}")
        self.assertEqual(response.status_code, 503)
        runtime.assert_not_called()
        session.refresh_from_db()
        self.assertIsNone(session.purgeRequestedAt)
        self.assertIsNone(session.purgedAt)
