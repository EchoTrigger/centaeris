"""Historical search hits must open through the same HTTP projection as the Web reader."""
from django.test import TestCase

from .session_record_test_fixtures import SessionRecordFixture
from .transcript_validation import validate_transcript_page, validate_transcript_patches


class HistoricalTranscriptTests(SessionRecordFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.path = f"/api/sessions/{self.session.pk}/transcript"
        self.run = self.message_run(self.session)
        self.commit(self.run, "agent_run_started", {"userObjective": self.run.prompt})
        self.commit(self.run, "user_message", {"messageId": "question", "text": self.run.prompt})

    def finish(self):
        self.commit(self.run, "assistant_message", {"messageId": "reply", "modelMarkdown": "Done", "status": "done"})
        self.commit(self.run, "agent_run_completed", {})
        self.run.status = "completed"
        self.run.save(update_fields=["status"])

    def get(self, path, **params):
        response = self.client.get(path, params)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def test_search_opens_public_summary_with_same_snapshot_and_patch_identity(self):
        hidden = self.commit(self.run, "phase_event", {"stage": "model_process_state", "processState": "thinking"})
        summary = self.commit(self.run, "phase_event", {"stage": "model_process_summary", "message": "正在核对权限"})
        self.finish()
        search = self.get(f"/api/workspaces/{self.workspace.pk}/sessions/search", query="核对权限")
        hit, = search["matches"]
        self.assertEqual(hit["match"]["kind"], "stage")
        target = self.get(self.path, anchorEventId=hit["match"]["eventId"])
        page = target["page"]
        validate_transcript_page(page, page)
        notice = page["blocks"][-1]
        self.assertEqual(target["targetBlockId"], "notice:" + summary.pk)
        self.assertEqual(notice["blockId"], target["targetBlockId"])
        self.assertEqual(notice["orderKey"]["sourceSequence"], hit["match"]["sourceSequence"])
        self.assertEqual(notice["body"], {
            "kind": "notice", "noticeType": "model_process_summary", "status": "running",
            "content": {"inlineContent": "正在核对权限", "sourceRef": None},
        })
        self.assertEqual(self.get(self.path)["blocks"][:-1], page["blocks"])
        params = {"afterSourceHighWater": str(hidden.sequence - 1), "throughSourceHighWater": str(summary.sequence),
                  "projectionGeneration": page["projectionGeneration"]}
        patches = self.get(self.path + "/patches", **params)
        validate_transcript_patches(patches, {**page, **params})
        self.assertEqual(patches["patches"][0]["upserts"], [notice])
        self.assertEqual(self.client.get(self.path, {"anchorEventId": hidden.pk}).status_code, 404)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.path, {"anchorEventId": summary.pk}).status_code, 404)

    def test_large_summary_reads_are_scoped_and_private_stages_do_not_resolve(self):
        text = "正在核对权限" * 1024
        summary = self.commit(self.run, "phase_event", {"stage": "model_process_summary", "message": text})
        hidden = self.commit(self.run, "phase_event", {"stage": "model_process_state", "message": text})
        self.finish()
        page = self.get(self.path, anchorEventId=summary.pk)["page"]
        content = page["blocks"][-1]["body"]["content"]
        self.assertIsNone(content["inlineContent"])
        query = {**content["sourceRef"], "offset": "0", "projectionGeneration": page["projectionGeneration"]}
        self.assertEqual(self.get(self.path + "/content", **query)["content"], text)
        forged = {**query, "refId": "session-event:" + hidden.pk, "revision": str(hidden.sequence)}
        self.assertEqual(self.client.get(self.path + "/content", forged).status_code, 409)
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.path + "/content", query).status_code, 404)

    def test_legacy_tool_outcomes_distinguish_abort_from_failure_and_success(self):
        outcomes = (("successWithOutput", "completed"), ("successNoOutput", "completed"),
                    ("successNoMatches", "completed"), ("failed", "failed"),
                    ("denied", "failed"), ("aborted", "interrupted"))
        for state, _ in outcomes:
            identity = {"callId": "call-" + state, "toolName": "shell"}
            self.commit(self.run, "tool_call", {**identity, "displayTarget": "example"})
            self.commit(self.run, "tool_result", {**identity, "resultState": state, "summary": "example",
                                                  "outputByteLength": 0})
        self.finish()
        page = self.get(self.path)
        validate_transcript_page(page, page)
        tools = [b["body"] for b in page["blocks"] if b["body"]["kind"] == "tool"]
        self.assertEqual([(tool["callId"], tool["status"]) for tool in tools],
                         [("call-" + state, expected) for state, expected in outcomes])
