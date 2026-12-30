"""Exercise citation binding through the same transcript keys as the Web client."""
import json

from asgiref.sync import async_to_sync
from django.test import TransactionTestCase, override_settings

from .test_chat_materials import ChatMaterialFixture


@override_settings(WORKSPACE_EXECUTOR="worker", MATERIAL_BM25_ENABLED=True)
class ChatCitationTests(ChatMaterialFixture, TransactionTestCase):
    serialized_rollback = True

    def test_transcript_binds_result_without_a_raw_material_download(self):
        result = self.dispatch.receive(self.intent())
        hit, = json.loads(result["result"])["hits"]
        text = "Limit [[cite:" + hit["citationRef"] + "]]"
        self.dispatch.reserve("b" * 64)
        self.dispatch.receive({"op": "text", "text": text})
        self.dispatch.receive({
            "op": "settle", "status": "success", "error": "", "usage": {"total_tokens": 321},
            "response": {"output": [{"type": "message", "role": "assistant",
                                     "content": [{"type": "output_text", "text": text}]}]},
        })
        self.dispatch.finish(True)
        url = f"/api/sessions/{self.run_record.session_id}/transcript"
        page = self.client.get(url).json()
        block, = [b for b in page["blocks"] if b["body"]["kind"] == "tool"]
        self.assertIsNone(block["body"]["outputRef"])
        sequence = block["orderKey"]["sourceSequence"]
        query = {"sequence": sequence}
        binding, = self.client.get(url + "/citations", query).json()["bindings"]
        self.assertEqual(binding["sourceToolCallId"], block["body"]["callId"])
        ref, = binding["snapshot"]["answer"]["references"]
        citation = "/api/citations/" + ref["citationId"]
        self.assertEqual(self.client.get(citation).status_code, 200)
        self.grant.delete()
        after, = self.client.get(url + "/citations", query).json()["bindings"]
        self.assertEqual(after["snapshot"]["citations"], [])
        self.assertEqual(self.client.get(citation).status_code, 404)
        self.assertEqual(self.client.get(citation + "/passage").status_code, 404)
        body = self.run_record.events.get(sequence=sequence).payload["payload"]
        denied = self.client.get(url + "/content", {
            "refId": "tool-output:" + body["callId"], "revision": "2",
            "projectionGeneration": page["projectionGeneration"],
            "byteLength": str(body["outputByteLength"]), "offset": "0",
        })
        self.assertEqual(denied.status_code, 409)
        self.assertNotIn(b"543", denied.content)

        async def replay():
            return b"".join([part async for part in response.streaming_content])

        response = self.client.get(
            f"/api/sessions/{self.run_record.session_id}/agent-runs/{self.run_record.pk}/events",
        )
        self.assertEqual(response.status_code, 200)
        stream = async_to_sync(replay)()
        events = [json.loads(line[5:])["event"] for line in stream.splitlines() if line.startswith(b"data:")]
        self.assertEqual(events[-1]["type"], "agent_run_completed")
        self.assertNotIn("Travel", json.dumps([event["payload"] for event in events]))
        self.assertFalse({"tool_call", "tool_result", "model_response"} & {event["type"] for event in events})
