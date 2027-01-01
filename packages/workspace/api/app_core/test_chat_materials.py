"""Actual Web admission, indexed text, tool replay and answer citations."""
import json
from unittest.mock import patch

from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from .chat_dispatch import ChatDispatch
from .material_contract import KnowledgeError
from .material_identity import processing_spec_digest
from .models import (
    AgentRun, MaterialEvidenceReceipt, MaterialProcessor, ModelRunLog, ProcessingSpecification,
    WorkspaceGroup, WorkspaceMembership,
)
from .session_event import citation_snapshot
from .material_test_support import processing_specification
from .test_quota_dispatch import create_model
from .test_shared_material_retrieval import SharedMaterialFixture
from .test_workspace_run_lease import WebRunFixture
from .workspace_run_lease import claim_workspace_run


class ChatMaterialFixture(SharedMaterialFixture, WebRunFixture):
    def setUp(self):
        super().setUp()
        self.model = create_model(self.workspace)
        member = WorkspaceMembership.objects.get(workspace=self.workspace, user=self.user)
        member.role = "member"
        member.save(update_fields=["role"])
        self.group = WorkspaceGroup.objects.create(workspace=self.workspace, name="Readers", createdBy=self.user)
        self.group.members.add(member)
        self.source = self.new_source("Policies")
        self.grant = self.grant_source(self.source)
        spec = processing_specification()
        self.spec = ProcessingSpecification.objects.create(specDigest=processing_spec_digest(spec), payload=spec)
        MaterialProcessor.objects.update_or_create(name="document", defaults={"specification": self.spec})
        text = "Travel limit is 543."
        self.owner = self.file("Policy.txt", text)
        self.index(self.owner, text)
        hidden = self.new_source("Unselected")
        self.grant_source(hidden)
        self.index(self.file("Hidden.txt", "Travel restricted.", source=hidden), "Travel restricted.")
        accepted = self.post(sourceIds=[self.source.pk])
        self.assertEqual(accepted.status_code, 202, accepted.content)
        self.run_record = AgentRun.objects.get(pk=accepted.json()["agentRunId"])
        self.dispatch = ChatDispatch(claim_workspace_run(self.run_record.pk))
        start = self.dispatch.start(True)
        self.assertIn("Policies", start["messages"][-2]["content"])
        self.assertNotIn("Unselected", str(start))
        self.assertEqual(self.run_record.allocation_state, "neverAllocated")

    def intent(self, name="search_materials", call_id="search", **args):
        args = args or {"query": "Travel", "scope": "shared"}
        self.dispatch.reserve("a" * 64)
        self.dispatch.receive({
            "op": "settle", "status": "success", "error": "", "usage": {"total_tokens": 123},
            "response": {"output": [{"type": "function_call", "name": name, "callId": call_id,
                                     "arguments": json.dumps(args)}]},
        })
        return {"op": "beginTool", "name": name, "callId": call_id, "arguments": args}


@override_settings(MATERIAL_BM25_ENABLED=True)
class ChatMaterialTests(ChatMaterialFixture, TransactionTestCase):
    serialized_rollback = True

    def answer(self, dispatch, text):
        dispatch.reserve("b" * 64)
        dispatch.receive({"op": "text", "text": text})
        dispatch.receive({
            "op": "settle", "status": "success", "error": "", "usage": {"total_tokens": 321},
            "response": {"output": [{"type": "message", "role": "assistant",
                                     "content": [{"type": "output_text", "text": text}]}]},
        })
        dispatch.finish(True)

    def test_search_read_replay_and_cite_selected_source(self):
        intent = self.intent(call_id="x" * 192)
        result = self.dispatch.receive(intent)
        self.assertNotIn("restricted", result["result"])
        output = json.loads(result["result"])
        self.assertNotIn("receiptId", output)
        self.assertNotIn("citationIds", output)
        hit, = output["hits"]
        with patch("app_core.chat_materials.dispatch_material", side_effect=AssertionError("duplicate")):
            self.assertEqual(self.dispatch.receive(intent), result)
        read = self.dispatch.receive(self.intent("read_material", "read", **hit["readMaterial"]))
        item, = json.loads(read["result"])["items"]
        self.assertIn("543", item["content"])
        text = "Travel limit is 543. [[cite:" + item["citationRef"] + "]]"
        self.answer(self.dispatch, text)
        self.run_record.refresh_from_db()
        self.assertEqual(self.run_record.allocation_state, "neverAllocated")
        self.assertEqual(MaterialEvidenceReceipt.objects.count(), 2)
        self.assertEqual(self.run_record.events.filter(payload__type="tool_result").count(), 2)
        before = citation_snapshot(self.run_record)
        self.assertEqual([ref["ref"] for ref in before["answer"]["references"]], [item["citationRef"]])
        self.assertEqual(len(before["citations"]), 2)
        self.grant.delete()
        self.assertEqual(citation_snapshot(self.run_record)["citations"], [])
        follow = self.post(f"{self.create_url}/{self.run_record.session_id}/messages",
                           operationId="followup", text="repeat", sourceIds=[])
        self.assertEqual(follow.status_code, 202, follow.content)
        next_turn = ChatDispatch(claim_workspace_run(follow.json()["agentRunId"]))
        self.assertEqual(next_turn.start(True)["messages"], [{"role": "user", "content": "repeat"}])
        self.answer(next_turn, "safe followup")
        self.grant_source(self.source)
        url = f"{self.create_url}/{self.run_record.session_id}/messages"
        for op in ("later", "after_failure"):
            accepted = self.post(url, operationId=op, text=op, sourceIds=[self.source.pk])
            self.assertEqual(accepted.status_code, 202, accepted.content)
            later = ChatDispatch(claim_workspace_run(accepted.json()["agentRunId"]))
            messages = later.start(True)["messages"]
            self.assertIn({"role": "assistant", "content": "safe followup"}, messages)
            self.assertNotIn("543", str(messages))
            later.finish(False)

    def test_summary_cannot_cross_material_revocation_or_the_new_history_boundary(self):
        self.dispatch.receive(self.intent())
        self.answer(self.dispatch, "Travel limit is 543.")
        url = f"{self.create_url}/{self.run_record.session_id}/messages"

        def follow(prompt, source_ids):
            response = self.post(url, operationId=prompt, text=prompt, sourceIds=source_ids)
            self.assertEqual(response.status_code, 202, response.content)
            return ChatDispatch(claim_workspace_run(response.json()["agentRunId"]))

        current = follow("compact", [self.source.pk])
        self.assertEqual(current.start(True)["context"]["turnEnds"], [2])
        current.receive({"op": "reserve", "fingerprint": "c" * 64, "summaryThrough": 2})
        current.receive({
            "op": "settle", "status": "success", "error": "", "usage": {"total_tokens": 17},
            "response": {"output": [{"type": "message", "role": "assistant",
                                     "content": [{"type": "output_text", "text": "private 543"}]}]},
        })
        self.grant.delete()
        with self.assertRaises(KnowledgeError):
            current.reserve("d" * 64)
        AgentRun.objects.filter(pk=current.lease.run_id).update(lease_expires_at=timezone.now())
        takeover = ChatDispatch(claim_workspace_run(current.lease.run_id))
        with self.assertRaises(ValueError):
            takeover.start(True)
        takeover.finish(False)
        safe = follow("fresh", [])
        request = safe.start(True)
        self.assertEqual(request["messages"], [{"role": "user", "content": "fresh"}])
        self.assertEqual(request["context"], {"window": self.model.contextTokens, "turnEnds": []})
        self.answer(safe, "safe")
        self.grant_source(self.source)
        later = follow("restored", [self.source.pk]).start(True)
        self.assertEqual(later["context"], {"window": self.model.contextTokens, "turnEnds": [2]})
        self.assertNotIn("543", str(later["messages"]))

    def test_snapshot_survives_interruption_before_tool_result(self):
        intent = self.intent()
        with patch("app_core.chat_materials.append_tool_result_locked", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.dispatch.receive(intent)
        AgentRun.objects.filter(pk=self.run_record.pk).update(lease_expires_at=timezone.now())
        takeover = ChatDispatch(claim_workspace_run(self.run_record.pk))
        self.assertEqual(len(takeover.start(True)["replay"]), 1)
        with patch("app_core.chat_materials.dispatch_material", side_effect=AssertionError("duplicate")):
            result = takeover.receive(intent)
        self.assertIn("543", result["result"])
        self.assertEqual(self.run_record.events.filter(payload__type="tool_result").count(), 1)

    def test_revoked_source_cannot_resume_a_derived_query(self):
        self.intent()
        self.grant.delete()
        AgentRun.objects.filter(pk=self.run_record.pk).update(lease_expires_at=timezone.now())
        takeover = ChatDispatch(claim_workspace_run(self.run_record.pk))
        with self.assertRaisesRegex(ValueError, "chat_response_conflict"):
            takeover.start(True)
        self.assertFalse(self.run_record.events.filter(payload__type="tool_call").exists())

    def test_revocation_rejects_snapshot_replay_and_next_outbound(self):
        intent = self.intent()
        self.dispatch.receive(intent)
        self.grant.delete()
        with self.assertRaises(KnowledgeError):
            self.dispatch.receive(intent)
        with self.assertRaises(KnowledgeError):
            self.dispatch.reserve("c" * 64)
        self.assertEqual(ModelRunLog.objects.count(), 1)

    def test_revision_change_blocks_next_outbound(self):
        self.dispatch.receive(self.intent())
        self.update_file(self.owner, "Travel revised.")
        with self.assertRaises(KnowledgeError):
            self.dispatch.reserve("c" * 64)
        self.assertEqual(ModelRunLog.objects.count(), 1)

    def test_worker_cannot_supply_results_or_change_request(self):
        intent = self.intent()
        with self.assertRaises(ValueError):
            self.dispatch.receive({**intent, "arguments": {"query": "another"}})
        with self.assertRaises(ValueError):
            self.dispatch.receive({**intent, "op": "tool", "result": "1"})
        self.assertFalse(self.run_record.events.filter(payload__type="tool_call").exists())

    def test_execution_file_is_not_a_web_read(self):
        with self.assertRaisesRegex(ValueError, "chat_tool_invalid"):
            self.intent("read_material", input_ref="unused", delivery="execution_file")
        self.assertFalse(self.run_record.events.filter(payload__type="tool_call").exists())
