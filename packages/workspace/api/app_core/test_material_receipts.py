import json
from types import SimpleNamespace

from django.contrib.auth.models import User
from django.test import TestCase

from . import material_receipts as receipts
from .answer_citations import plain_answer
from .models import AgentRun, ModelConfig, SessionEvent, Workspace, WorkspaceMembership
from .session_event import citation_snapshot
from .testing import create_session


class MaterialReceiptTests(TestCase):
    def setUp(self):
        user = User.objects.create_user(username="receipt-owner")
        workspace = Workspace.objects.create(name="Receipts", createdBy=user)
        WorkspaceMembership.objects.create(workspace=workspace, user=user, role="owner")
        session = create_session(workspace=workspace, owner=user)
        model = ModelConfig.objects.create(id="receipt-model", displayName="Receipt")
        self.run = AgentRun.objects.create(workspace=workspace, session=session, user=user, modelConfig=model, prompt="read")
        self.access = SimpleNamespace(agent_run=self.run, authorization_digest="sha256:" + "a" * 64)
        self.arguments = {"input_ref": "input-1"}
        self.evidence = {"inputRef": "input-1", "ownerRef": "source-1", "ownerKind": "sourceObject",
                         "displayName": "Source", "evidenceKind": "workspaceSource", "ownerSha256": "sha256:" + "b" * 64,
                         "ownerGeneration": 1, "representationId": "representation:sha256:" + "c" * 64,
                         "specDigest": "sha256:" + "d" * 64, "evidenceSha256": "sha256:" + "e" * 64,
                         "locator": {"kind": "textSpan", "startLine": 1, "endLine": 1},
                         "citationAllowed": True, "content": "trusted evidence"}
        self.result = {"disposition": "ready", "items": [self.evidence]}

    def event(self, kind, payload, run=None):
        run = run or self.run
        sequence = SessionEvent.objects.count() + 1
        return SessionEvent.objects.create(eventId=f"event-{sequence}", workspace=run.workspace, session=run.session,
            agent_run=run, sequence=sequence, agent_run_sequence=sequence, projects_to_agent_run_stream=True,
            payload={"schemaVersion": "session.event.v1", "eventVersion": 1, "sequence": sequence,
                "eventId": f"event-{sequence}", "sessionId": run.session_id, "agentRunId": run.pk,
                "createdAtMs": 1, "type": kind, "turnId": run.turn_id, "payload": payload}, createdAtMs=1)

    def call(self, provider=receipts.PROVIDER_ID, arguments=None, call_id="call-1"):
        return self.event("tool_call", {"callId": call_id, "toolName": "read_material", "providerId": provider,
            "normalizedInput": self.arguments if arguments is None else arguments})

    def persist(self, call_id="call-1", result=None):
        call = receipts.authorize_call(self.access, call_id, "read_material", self.arguments)
        return receipts.persist_receipt(self.access, call, "read_material", self.result if result is None else result)

    def finish(self, output, state="successWithOutput", call_id="call-1"):
        return self.event("tool_result", {"callId": call_id, "toolName": "read_material", "resultState": state,
            "modelContent": json.dumps(output), "outputComplete": True})

    def answer(self, text):
        return self.event("assistant_message", {"messageId": "assistant-1", "modelMarkdown": text,
            "status": "done", "artifactRefs": []})

    def test_parallel_results_bind_only_marked_passages_in_first_use_order(self):
        search = self.event("tool_call", {"callId": "search", "toolName": "search_materials",
            "providerId": receipts.PROVIDER_ID, "normalizedInput": {"query": "x"}})
        self.call()
        read = self.persist()
        self.finish(read)
        raw = {"hits": [self.evidence, {**self.evidence, "citationAllowed": False},
                        {**self.evidence, "inputRef": "input-2"}]}
        output = receipts.persist_receipt(self.access, search, "search_materials", raw)
        self.assertEqual([h.get("citationRef") for h in output["hits"]], ["S101", None, "S103"])
        self.assertNotIn("citationRef", self.evidence)
        self.assertEqual(read["items"][0]["citationRef"], "S201")
        self.event("tool_result", {"callId": "search", "toolName": "search_materials",
            "resultState": "successWithOutput", "outputComplete": True, "modelContent": json.dumps(output)})
        self.assertEqual(citation_snapshot(self.run)["answer"], {"sourceSequence": None, "references": []})
        literal = "`[[cite:S101]]`\n~~~text\n[[cite:S101]]\n~~~\n"
        literal += "\n    [[cite:S101]]\n\n> ```\n> [[cite:S101]]\n> ```\n"
        text = literal + "S101 [[cite:S102]]A[[cite:S103,S201]]B[[cite:S103]]C[[cite:S101,?]]"
        final = self.answer(text)
        self.assertEqual(plain_answer(text), literal + "S101 ABC")
        snapshot = citation_snapshot(self.run)
        self.assertEqual(len(snapshot["citations"]), 3)
        first = {"ref": "S103", "citationId": output["citationIds"][1], "number": 1}
        second = {"ref": "S201", "citationId": read["citationIds"][0], "number": 2}
        self.assertEqual(snapshot["answer"], {"sourceSequence": str(final.sequence), "references": [first, second]})
        self.client.force_login(self.run.user)
        url = f"/api/sessions/{self.run.session_id}/transcript/citations?sequence=1&sequence=2"
        bindings = self.client.get(url).json()["bindings"]
        self.assertEqual([b["snapshot"]["answer"]["references"] for b in bindings], [[first], [second]])

    def test_no_implicit_answer_sources_or_retroactive_evidence(self):
        self.call()
        output = self.persist()
        self.answer("Source S101 and [[cite:S101,S999]]")
        self.finish(output)
        self.assertEqual(citation_snapshot(self.run)["answer"]["references"], [])
        self.answer("Source S101")
        self.assertEqual(citation_snapshot(self.run)["answer"]["references"], [])
        self.answer("Answer[[cite:S101]]")
        self.event("assistant_message", {"modelMarkdown": "Partial[[cite:S101]]", "status": "error"})
        self.assertEqual(citation_snapshot(self.run)["answer"], {"sourceSequence": None, "references": []})

    def test_historical_run_keeps_unmarked_receipt_and_tool_sources(self):
        AgentRun.objects.filter(pk=self.run.pk).update(explicit_answer_citations=False)
        self.run.refresh_from_db()
        self.call()
        output = self.persist()
        self.assertNotIn("citationRef", output["items"][0])
        self.finish(output)
        self.answer("Historical response")
        snapshot = citation_snapshot(self.run)
        self.assertIsNone(snapshot["answer"])
        self.assertEqual(len(snapshot["citations"]), 1)

    def closure(self, call_id="call-1"):
        sequence = SessionEvent.objects.count() + 1
        return SessionEvent.objects.create(
            eventId=f"closure-{sequence}", workspace=self.run.workspace, session=self.run.session,
            agent_run=self.run, sequence=sequence, agent_run_sequence=None, session_level=True,
            projects_to_agent_run_stream=False,
            payload={"type": "tool_call_closure", "turnId": self.run.turn_id, "payload": {
                "callId": call_id, "toolName": "read_material", "resultState": "blocked",
                "modelContent": "closed before execution", "outputComplete": True,
                "recovery": "not_executed", "callEventId": None,
                "triggerAgentRunId": "agent_run_trigger", "triggerTurnId": "turn_trigger"}},
            createdAtMs=1,
        )

    def test_recovered_closure_does_not_grant_a_new_citation_projection(self):
        self.call()
        self.persist()
        # The old run ends with a session-level closure, not a durable tool_result.
        self.closure()
        self.assertEqual(receipts.citation_projections(self.run), [])

    def test_historical_read_material_result_receipt_still_projects(self):
        from copy import deepcopy

        call = self.call()
        output = self.persist()
        result = self.finish(output)
        # Imported history has this transport name in both durable events and a prior receipt.
        for event in (call, result):
            event_payload = deepcopy(event.payload)
            event_payload["payload"]["toolName"] = "read_material_result"
            SessionEvent.objects.filter(pk=event.pk).update(payload=event_payload)
        citation, = receipts.citation_projections(self.run)
        self.assertEqual(citation.citationId, output["citationIds"][0])
        self.assertEqual(citation.sourceToolName, "read_material_result")
        self.assertEqual(citation.locator, self.evidence["locator"])

    def test_requires_committed_first_party_call_and_exact_arguments(self):
        with self.assertRaises(ValueError):
            self.persist()
        self.call(provider="external.mcp")
        with self.assertRaises(ValueError):
            self.persist()
        self.call(arguments={"input_ref": "other"}, call_id="call-2")
        with self.assertRaises(ValueError):
            self.persist("call-2")

    def test_snapshot_waits_for_success_and_publishes_without_terminal(self):
        self.client.force_login(self.run.user)
        url = f"/api/sessions/{self.run.session_id}/agent-runs/{self.run.id}/citations"
        self.call()
        output = self.persist()
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.json()["citations"], [])
        result = self.finish(output)
        self.assertEqual(receipts.citation_projections(self.run, result.sequence - 1), [])
        snapshot = self.client.get(url).json()
        self.assertEqual(snapshot["throughSequence"], result.sequence)
        self.assertEqual(snapshot["citations"], [{"citationId": output["citationIds"][0], "inputRef": "input-1",
            "displayName": "Source", "sourceToolCallId": "call-1", "passage": None,
            "sourceUrl": f"/api/citations/{output['citationIds'][0]}"}])
        self.assertEqual(self.client.get(url).json(), snapshot)
        self.assertEqual(receipts.SessionCitationProjection.objects.filter(agent_run=self.run).count(), 1)
        self.assertEqual(SessionEvent.objects.filter(agent_run=self.run, payload__type="citation_recorded").count(), 0)

    def test_snapshot_rejects_foreign_session_and_revoked_membership(self):
        self.client.force_login(self.run.user)
        base = f"/api/sessions/{self.run.session_id}/agent-runs/{self.run.id}/citations"
        self.assertEqual(self.client.get(base.replace(self.run.session_id, "other-session")).status_code, 404)
        WorkspaceMembership.objects.filter(workspace=self.run.workspace, user=self.run.user).delete()
        self.assertEqual(self.client.get(base).status_code, 404)

    def test_receipt_is_durable_idempotent_and_waits_for_success(self):
        self.call()
        output = self.persist()
        self.assertEqual(self.persist(), output)
        self.assertEqual(receipts.MaterialEvidenceReceipt.objects.count(), 1)
        self.assertEqual(receipts.citation_projections(self.run), [])
        result_event = self.finish(output)
        projected = receipts.citation_projections(self.run)
        self.assertEqual(len(projected), 1)
        self.assertEqual(projected[0].sourceToolCallId, "call-1")
        self.assertEqual(projected[0].sequence, result_event.sequence)
        self.assertEqual(projected[0].locator, self.evidence["locator"])
        self.assertEqual(receipts.citation_projections(self.run)[0].citationId, projected[0].citationId)

    def test_failed_or_changed_result_never_publishes(self):
        for index, state in enumerate(["failed", "denied", "aborted", "successWithOutput"]):
            call_id = f"call-{index}"
            self.call(call_id=call_id)
            output = self.persist(call_id)
            if state == "successWithOutput":
                output = {**output, "items": []}
            self.finish(output, state, call_id)
        self.assertEqual(receipts.citation_projections(self.run), [])

    def test_pending_and_empty_evidence_do_not_create_receipts(self):
        self.call()
        for result in [{"disposition": "pending", "missing": []}, {"disposition": "ready", "items": []}]:
            self.assertEqual(self.persist(result=result), result)
        self.assertEqual(receipts.MaterialEvidenceReceipt.objects.count(), 0)

    def test_conflicting_replay_fails_and_external_copy_cannot_bind(self):
        self.call()
        output = self.persist()
        with self.assertRaises(ValueError):
            self.persist(result={**self.result, "extra": "changed"})
        self.call(provider="external.mcp", call_id="external-call")
        self.finish(output, call_id="external-call")
        self.assertEqual(receipts.citation_projections(self.run), [])

    def test_cross_run_and_wrong_turn_cannot_bind(self):
        self.call()
        output = self.persist()
        other = AgentRun.objects.create(workspace=self.run.workspace, session=self.run.session,
            user=self.run.user, modelConfig=self.run.modelConfig, prompt="other")
        with self.assertRaises(ValueError):
            receipts.authorize_call(SimpleNamespace(agent_run=other), "call-1", "read_material", self.arguments)
        event = self.finish(output)
        # Bypass append-only save only to simulate an invalid imported contract fixture.
        changed = {**event.payload, "turnId": "other-turn"}
        SessionEvent.objects.filter(pk=event.pk).update(payload=changed)
        self.assertEqual(receipts.citation_projections(self.run), [])

    def test_receipts_and_legacy_events_survive_projection_rebuild_together(self):
        from .session_event import rebuild_agent_run_citation_projection
        self.call()
        output = self.persist()
        self.finish(output)
        legacy = {field: self.evidence[field] for field in receipts.EVIDENCE_FIELDS}
        self.event("citation_recorded", {**legacy, "citationId": "citation:legacy",
            "sourceToolCallId": "legacy-call", "sourceToolName": "read"})
        for _ in range(2):
            projected = rebuild_agent_run_citation_projection(self.run)
            self.assertEqual({item.citationId for item in projected}, {"citation:legacy", output["citationIds"][0]})

    def test_explicit_history_deletion_removes_its_receipt(self):
        call = self.call()
        self.persist()
        SessionEvent.objects.filter(pk=call.pk).delete()
        self.assertFalse(receipts.MaterialEvidenceReceipt.objects.exists())

    def test_receipt_is_immutable_and_truncated_output_is_not_evidence(self):
        self.call()
        output = self.persist()
        receipt = receipts.MaterialEvidenceReceipt.objects.get()
        with self.assertRaises(ValueError):
            receipt.save()
        event = self.finish(output)
        changed = {**event.payload, "payload": {**event.payload["payload"], "outputComplete": False}}
        SessionEvent.objects.filter(pk=event.pk).update(payload=changed)
        self.assertEqual(receipts.citation_projections(self.run), [])

    def authorize_source(self, *, declared=True, personal_library=False, owner_kind="sourceObject"):
        from .agent_run_authorization_factory import create_agent_run_authorization
        inputs = [{"schema": "runtime.declared_input.v1", "inputRef": "input-1", "displayName": "Source",
            "contentType": "text/plain", "sizeBytes": 7,
            "inputIdentity": {"ownerKind": owner_kind, "ownerId": "source-1", "generation": 1,
                "sha256": self.evidence["ownerSha256"]}}] if declared else []
        return create_agent_run_authorization(self.run, image_digest="sha256:" + "f" * 64,
            declared_inputs=inputs, personal_library=personal_library)

    def source_read(self, *, owner_kind="sourceObject", provider="centaeris.builtin"):
        self.event("tool_call", {"callId": "file-read", "toolName": "read", "providerId": provider,
            "normalizedInput": {"input_ref": "input-1"}})
        self.event("tool_result", {"callId": "file-read", "toolName": "read", "resultState": "successWithOutput",
            "modelContent": "trusted", "outputComplete": True})
        return self.event("source_associated", {"associationId": "source:read-one", "inputRef": "input-1",
            "sourceIdentity": {"sourceRef": owner_kind + ":source-1", "revision": "1",
                "sha256": self.evidence["ownerSha256"]}, "sourceToolName": "read", "sourceToolCallId": "file-read",
            "range": {"startLine": 2, "endLine": 3}})

    def test_generic_read_source_rebuild_uses_captured_identity_and_existing_citation_ids(self):
        import hashlib
        from .session_event import rebuild_agent_run_citation_projection
        self.authorize_source()
        event = self.source_read()
        expected = "citation:" + hashlib.sha256(b"".join(value.encode() + b"\0" for value in
            (self.run.pk, "input-1", "source-1", self.evidence["ownerSha256"], "lines:2-3"))).hexdigest()
        for _ in range(2):
            citation, = rebuild_agent_run_citation_projection(self.run)
            self.assertEqual(citation.citationId, expected)
            self.assertEqual(citation.sequence, event.sequence)
            self.assertEqual(citation.locator, {"startLine": 2, "endLine": 3})
            self.assertEqual(citation.ownerRef, "source-1")
        self.assertFalse(SessionEvent.objects.filter(agent_run=self.run, payload__type="citation_recorded").exists())
        # No live SourceObject exists. Presentation relies on the authorized immutable identity.

    def test_installed_library_source_survives_run_restore_with_current_library_scope(self):
        from .models import RunMaterialAdmission, RunMaterialScope, SessionMaterialInput
        from .session_event import rebuild_agent_run_citation_projection
        self.authorize_source(declared=False, personal_library=True)
        previous = AgentRun.objects.create(workspace=self.run.workspace, session=self.run.session,
            user=self.run.user, modelConfig=self.run.modelConfig, prompt="previous")
        resolved = {"schema": "runtime.resolved_input.v1", "inputRef": "input-1", "objectRef": "source-1",
            "ownerKind": "userLibraryObject", "sourceVersion": "1", "sha256": self.evidence["ownerSha256"],
            "displayName": "Source", "contentType": "text/plain", "sizeBytes": 7, "virtualPath": "inputs/source-one.txt",
            "evidenceKind": "userProvided", "citationAllowed": True}
        record = SessionMaterialInput.objects.create(id="installed-source", session=self.run.session,
            identity_key="a" * 64, input_ref="input-1", resolved=resolved, confirmed=True)
        RunMaterialAdmission.objects.create(agent_run=previous, material_input=record, confirmed=True)
        self.source_read(owner_kind="userLibraryObject")
        self.assertEqual(len(rebuild_agent_run_citation_projection(self.run)), 1)
        RunMaterialScope.objects.filter(agent_run=self.run).delete()
        self.assertEqual(len(rebuild_agent_run_citation_projection(self.run)), 0)
        RunMaterialAdmission.objects.create(agent_run=self.run, material_input=record, confirmed=True)
        self.assertEqual(len(rebuild_agent_run_citation_projection(self.run)), 1)
        record.resolved = {**resolved, "citationAllowed": False}
        record.save(update_fields=["resolved"])
        self.assertEqual(len(rebuild_agent_run_citation_projection(self.run)), 0)

    def test_historical_source_stream_reconstruction_preserves_original_identity_and_locator(self):
        from contextlib import aclosing
        from copy import deepcopy
        from unittest.mock import AsyncMock, patch

        from asgiref.sync import async_to_sync

        from . import agent_run_stream
        legacy = {field: self.evidence[field] for field in receipts.EVIDENCE_FIELDS}
        legacy["locator"] = {"kind": "pageRegion", "page": 4, "bbox": [0, 0, 100, 100]}
        original = self.event("citation_recorded", {**legacy, "citationId": "citation:" + "f" * 64,
            "sourceToolCallId": "legacy-call", "sourceToolName": "read"})
        raw = deepcopy(original.payload)
        record = {"sequence": original.sequence, "eventId": original.pk, "payload": original.payload}

        async def read_source_frame():
            with patch.object(
                agent_run_stream, "_load_postgres_page",
                new=AsyncMock(return_value=([record], original.sequence)),
            ):
                state = agent_run_stream._new_tail_state(original.sequence - 1)
                async with aclosing(agent_run_stream._drain_postgres(self.run, state)) as stream:
                    return await anext(stream)

        frame = async_to_sync(read_source_frame)()
        event = json.loads(frame.splitlines()[1].removeprefix("data: "))["event"]
        self.assertEqual(event["type"], "source_associated")
        self.assertEqual(event["eventId"], original.pk)
        self.assertEqual(event["sequence"], original.sequence)
        self.assertEqual(event["payload"]["associationId"], "citation:" + "f" * 64)
        self.assertEqual(event["payload"]["sourceIdentity"]["revision"], "1")
        self.assertNotIn("range", event["payload"])
        original.refresh_from_db()
        self.assertEqual(original.payload, raw)
        from .session_event import rebuild_agent_run_citation_projection
        citation, = rebuild_agent_run_citation_projection(self.run)
        self.assertEqual(citation.citationId, "citation:" + "f" * 64)
        self.assertEqual(citation.locator, legacy["locator"])
        from .source_associations import reconstruct_source_event
        direct = deepcopy(raw)
        for field in ("ownerGeneration", "representationId", "specDigest", "evidenceSha256"):
            del direct["payload"][field]
        direct["payload"]["locator"] = {"startLine": 1, "endLine": 1}
        self.assertEqual(reconstruct_source_event(direct)["payload"]["sourceIdentity"]["revision"], self.evidence["ownerSha256"])

    def test_upgraded_same_run_reread_preserves_the_original_direct_citation(self):
        import hashlib
        from copy import deepcopy
        from .session_event import rebuild_agent_run_citation_projection
        self.authorize_source()
        values = (self.run.pk, "input-1", "source-1", self.evidence["ownerSha256"], "lines:2-3")
        citation_id = "citation:" + hashlib.sha256(b"".join(value.encode() + b"\0" for value in values)).hexdigest()
        original = self.event("citation_recorded", {"citationId": citation_id, "inputRef": "input-1",
            "ownerRef": "source-1", "ownerKind": "sourceObject", "ownerSha256": self.evidence["ownerSha256"],
            "displayName": "Source", "evidenceKind": "workspaceSource", "sourceToolName": "read",
            "sourceToolCallId": "original-read", "locator": {"startLine": 2, "endLine": 3}})
        raw = deepcopy(original.payload)
        self.source_read()
        for _ in range(2):
            citation, = rebuild_agent_run_citation_projection(self.run)
            self.assertEqual(citation.citationId, citation_id)
            self.assertEqual(citation.sequence, original.sequence)
            self.assertEqual(citation.sourceToolCallId, "original-read")
            self.assertEqual(citation.locator, raw["payload"]["locator"])
        original.refresh_from_db()
        self.assertEqual(original.payload, raw)
