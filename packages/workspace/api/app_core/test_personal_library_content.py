"""Non-attached personal content through real authorization, processing and evidence."""

import json
from io import BytesIO
from tempfile import TemporaryDirectory
from uuid import uuid4

from asgiref.sync import async_to_sync
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Max
from django.test import TestCase, override_settings

from . import material_leases, platform_mcp
from .agent_run_authorization_factory import create_agent_run_authorization
from .assets import tombstone_stored_object
from .library_materials import library_descriptor
from .library_notes import save_note
from .material_access import MaterialAccessContext
from .material_contract import KnowledgeError, MAX_READ_BYTES, sha256_bytes
from .models import (
    AgentRun, DerivedRepresentation, MaterialEvidenceReceipt, MaterialOperation,
    MaterialProcessingTask, MaterialResultSnapshot, SessionAssetLink, SessionEvent,
    UserLibraryObject, WorkspaceMembership,
)
from .platform_material_commit import ProcessingOutput, commit_processing_output
from .test_personal_library_materials import PersonalLibraryMaterialFixture
from .testing import create_session


class PersonalLibraryContentTests(PersonalLibraryMaterialFixture, TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="personal-library-content-")
        self.addCleanup(temporary.cleanup)
        storage = override_settings(MEDIA_ROOT=temporary.name)
        storage.enable()
        self.addCleanup(storage.disable)
        super().setUp()

    def event(self, run, kind, payload):
        sequence = (SessionEvent.objects.filter(session_id=run.session_id).aggregate(value=Max("sequence"))["value"] or 0) + 1
        run_sequence = (SessionEvent.objects.filter(agent_run=run).aggregate(value=Max("agent_run_sequence"))["value"] or 0) + 1
        return SessionEvent.objects.create(
            eventId="content-event-" + uuid4().hex, workspace=run.workspace, session=run.session,
            agent_run=run, sequence=sequence, agent_run_sequence=run_sequence,
            projects_to_agent_run_stream=True, createdAtMs=sequence,
            payload={"type": kind, "turnId": run.turn_id, "payload": payload},
        )

    def invoke(self, run, name, arguments):
        platform_mcp.VALIDATORS[name].validate(arguments)
        call = self.event(run, "tool_call", {
            "providerId": "workspace.materials", "toolName": name,
            "callId": uuid4().hex, "normalizedInput": arguments,
        })
        return self.execute(run, call), call

    def execute(self, run, call):
        access = self.access(run)
        context = MaterialAccessContext(run.pk, access.authorization_digest,
                                       access.processing_specification, access.spec_digest)
        payload = call.payload["payload"]
        marker = platform_mcp.request_call_id.set(payload["callId"])
        try:
            return platform_mcp.execute_tool(context, payload["toolName"], payload["normalizedInput"])
        finally:
            platform_mcp.request_call_id.reset(marker)

    def finish(self, run, call, output):
        return self.event(run, "tool_result", {
            "callId": call.payload["payload"]["callId"],
            "toolName": call.payload["payload"]["toolName"],
            "resultState": "successWithOutput", "modelContent": json.dumps(output), "outputComplete": True,
        })

    def publish(self, operation_id, content):
        task = MaterialOperation.objects.select_related("task").get(pk=operation_id).task
        lease = material_leases.claim(task.pk, "personal-content-fixture", 60)
        self.assertIsNotNone(lease)
        raw = content.encode("utf-8")
        digest = sha256_bytes(raw)
        # Same single-native-page manifest shape used by platform commit tests.
        manifest = {"schema": "knowledge.derived_manifest.v1", "pageCount": 1, "pages": [{
            "pageText": {"schema": "knowledge.page_text.v1", "page": 1, "route": "nativeText",
                         "widthMillipoints": 1000, "heightMillipoints": 1000,
                         "text": content, "textSha256": digest,
                         "spans": [{"text": content, "bbox": [0, 0, 10000, 10000]}]},
            "canonicalStartByte": 0, "canonicalEndByte": len(raw),
            "canonicalStartLine": 1, "canonicalEndLine": 1 + content.count("\n"),
        }]}
        output = ProcessingOutput(task.pk, len(raw), digest, 0, None, manifest)
        commit_processing_output(lease, output, BytesIO(raw))
        task.refresh_from_db()
        self.assertEqual(task.status, "completed")
        return DerivedRepresentation.objects.get(pk=task.pk)

    def ready(self, owner, content):
        run = self.new_run()
        ref = library_descriptor(run, owner)["inputRef"]
        arguments = {"input_ref": ref}
        pending, pending_call = self.invoke(run, "read_material", arguments)
        self.assertEqual(pending["disposition"], "pending")
        operation_id = pending["operations"][0]["operationId"]
        self.assertEqual(MaterialProcessingTask.objects.count(), 1)
        self.assertEqual(MaterialOperation.objects.get(pk=operation_id).agent_run_id, run.pk)
        stored_pending = MaterialResultSnapshot.objects.get(call=pending_call)
        self.assertEqual(stored_pending.payload["response"], pending)
        self.assertNotIn("readWindow", stored_pending.payload)
        self.assertFalse(MaterialEvidenceReceipt.objects.exists())
        self.finish(run, pending_call, pending)
        status, status_call = self.invoke(run, "get_operation", {"operation_id": operation_id})
        self.assertEqual(status["status"], "pending")
        self.finish(run, status_call, status)
        representation = self.publish(operation_id, content)
        self.assertEqual(self.execute(run, pending_call), pending)
        self.assertFalse(MaterialEvidenceReceipt.objects.filter(call=pending_call).exists())
        status, status_call = self.invoke(run, "get_operation", {"operation_id": operation_id})
        self.assertEqual(status["status"], "completed")
        self.finish(run, status_call, status)
        page, call = self.invoke(run, "read_material", arguments)
        self.assertEqual(page["disposition"], "ready")
        self.assertEqual(page["items"][0]["representationId"], representation.pk)
        self.assertFalse(SessionAssetLink.objects.exists())
        return run, page, call, operation_id

    def snapshot(self, run):
        response = self.client.get(f"/api/sessions/{run.session_id}/agent-runs/{run.pk}/citations")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return response.json()

    def test_note_processing_pages_only_publish_committed_delivered_evidence(self):
        content = "界😀" * 20000 + "\nfinal line"
        note = self.new_note("No suffix", content)
        run, page, call, _operation = self.ready(note, content)
        self.assertEqual(call.payload["payload"]["normalizedInput"], {"input_ref": page["items"][0]["inputRef"]})
        self.client.force_login(self.user)
        self.assertEqual(self.snapshot(run)["citations"], [])
        saved = MaterialResultSnapshot.objects.get(call=call).payload["readWindow"]["item"]["content"]
        self.assertLessEqual(len(saved.encode()), MAX_READ_BYTES)
        self.assertTrue(content.startswith(saved))
        self.assertTrue(saved.startswith(page["items"][0]["content"]))
        receipt_count = MaterialEvidenceReceipt.objects.count()
        self.assertEqual(self.execute(run, call), page)
        self.assertEqual(MaterialEvidenceReceipt.objects.count(), receipt_count)
        chunks, citation_ids = [], []
        while True:
            item = page["items"][0]
            self.assertEqual(item["locator"]["startByte"], len("".join(chunks).encode("utf-8")))
            self.assertEqual(item["evidenceSha256"], sha256_bytes(item["content"].encode("utf-8")))
            chunks.append(item["content"])
            citation_ids.extend(page["citationIds"])
            self.finish(run, call, page)
            snapshot = self.snapshot(run)
            self.assertEqual({c["citationId"] for c in snapshot["citations"]}, set(citation_ids))
            self.assertEqual(len(snapshot["citations"]), len(citation_ids))
            self.assertEqual(self.snapshot(run), snapshot)
            continuation = page["page"]["nextCursor"]
            if continuation is None:
                break
            previous_citations = snapshot["citations"]
            page, call = self.invoke(run, "read_material", {"cursor": continuation})
            self.assertEqual(self.snapshot(run)["citations"], previous_citations)
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), content)
        citation = self.snapshot(run)["citations"][0]
        detail = self.client.get(citation["sourceUrl"])
        self.assertEqual(detail.status_code, 200)
        preview = self.client.get(detail.json()["citation"]["previewUrl"])
        self.assertEqual(preview.status_code, 200)

        async def read_preview():
            return b"".join([chunk async for chunk in preview.streaming_content])

        self.assertEqual(async_to_sync(read_preview)().decode("utf-8"), content)

    def test_legacy_cursor_finishes_saved_window_without_rereading(self):
        from unittest.mock import patch
        from .material_identity import canonical_json

        content = "界😀" * 10000
        note = self.new_note("Legacy", content)
        run, first, call, _ = self.ready(note, content)
        stored = MaterialResultSnapshot.objects.get(call=call)
        # Before bounded reads, a snapshot contained the entire requested line.
        window = stored.payload["readWindow"]
        del window["continueThroughLine"]
        raw = content.encode()
        window["item"].update(content=content, outputBytes=len(raw), truncated=False,
                              truncatedBy=None, nextOffset=None, evidenceSha256=sha256_bytes(raw))
        window["item"]["locator"]["endByte"] = len(raw)
        MaterialResultSnapshot.objects.filter(pk=stored.pk).update(
            payload=stored.payload, sha256=sha256_bytes(canonical_json(stored.payload)),
        )
        with patch("app_core.material_windows.read_verified_blocks", side_effect=AssertionError("reread")):
            self.assertEqual(self.execute(run, call), first)
            cursor = first["page"]["nextCursor"]
            last, _ = self.invoke(run, "read_material", {"cursor": cursor})
        self.assertEqual(first["items"][0]["content"] + last["items"][0]["content"], content)
        self.assertIsNone(last["page"]["nextCursor"])

    def test_byte_cursor_preserves_requested_line_boundary_and_projects_only_metadata(self):
        from .material_reads import bind_read_window

        first = "ab\n" + "甲😀" * 11000 + "\n"
        content = first + "must be on next line window"
        run, ready, _, _ = self.ready(self.new_note("Lines", content), content)
        item = ready["items"][0]
        _, rep = bind_read_window(self.access(run), {
            "inputRef": item["inputRef"], "representationId": item["representationId"],
        })
        self.assertIn("manifest", rep.get_deferred_fields())
        self.assertEqual(rep.canonicalIndex.pages, [[0, len(content.encode()), 1, "nativeText",
                                                    1, 1 + content.count("\n")]])
        page, _ = self.invoke(run, "read_material", {"input_ref": item["inputRef"], "max_lines": 2})
        chunks = []
        while True:
            part = page["items"][0]
            chunks.append(part["content"])
            self.assertLessEqual(part["endLine"], 2)
            cursor = page["page"]["nextCursor"]
            self.assertIsNotNone(cursor)
            if part["truncatedBy"] == "lines":
                break
            page, _ = self.invoke(run, "read_material", {"cursor": cursor})
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), first)
        last, _ = self.invoke(run, "read_material", {"cursor": cursor})
        self.assertEqual(last["items"][0]["content"], "must be on next line window")
        self.assertIsNone(last["page"]["nextCursor"])

    def test_pending_read_replay_rechecks_the_original_version(self):
        note = self.new_note("Pending version", "original")
        run = self.new_run()
        pending, call = self.invoke(run, "read_material", {"input_ref": library_descriptor(run, note)["inputRef"]})
        self.assertEqual(pending["disposition"], "pending")
        self.assertEqual(self.execute(run, call), pending)
        save_note(self.user, note.pk, save_id=uuid4().hex, base_generation=note.contentGeneration,
                  display_name=note.displayName, markdown="updated")
        with self.assertRaisesRegex(KnowledgeError, "stale_generation"):
            self.execute(run, call)

    def test_read_cursor_moves_to_the_next_line_window_and_pins_the_representation(self):
        content = "first line\nsecond line\nthird"
        note = self.new_note("Lines", content)
        run, ready, _call, _operation = self.ready(note, content)
        item = ready["items"][0]
        args = {"input_ref": item["inputRef"], "representation_id": item["representationId"],
                "start_line": 2, "max_lines": 1}
        first, call = self.invoke(run, "read_material", args)
        self.assertEqual(first["items"][0]["content"], "second line\n")
        self.assertEqual(first["items"][0]["locator"]["startLine"], 2)
        self.assertEqual(first["items"][0]["locator"]["endLine"], 2)
        cursor = first["page"]["nextCursor"]
        with self.assertRaisesRegex(KnowledgeError, "material_read_cursor_invalid"):
            self.invoke(run, "read_material", {"cursor": cursor + "tampered"})
        last, _ = self.invoke(run, "read_material", {"cursor": cursor})
        self.assertEqual(last["items"][0]["content"], "third")
        self.assertEqual(last["items"][0]["locator"]["startByte"], len(b"first line\nsecond line\n"))
        self.assertEqual(last["items"][0]["locator"]["startLine"], 3)
        self.assertIsNone(last["page"]["nextCursor"])
        beyond, _ = self.invoke(run, "read_material", {**args, "start_line": 4})
        self.assertEqual(beyond["items"][0]["content"], "")
        self.assertNotIn("locator", beyond["items"][0])
        self.assertNotIn("evidenceSha256", beyond["items"][0])
        self.assertNotIn("citationIds", beyond)
        self.assertEqual(self.execute(run, call), first)
        stored = MaterialResultSnapshot.objects.get(call=call)
        corrupted = stored.payload
        corrupted["readWindow"]["item"]["content"] = "changed after saving"
        MaterialResultSnapshot.objects.filter(pk=stored.pk).update(payload=corrupted)
        with self.assertRaisesRegex(KnowledgeError, "material_result_integrity_failed"):
            self.invoke(run, "read_material", {"cursor": cursor})

    def test_unattached_file_uses_the_same_processing_and_receipt_path(self):
        content = "file evidence 第一行\nsecond line"
        raw = content.encode("utf-8")
        key = default_storage.save("synthetic-original.txt", ContentFile(raw))
        owner = UserLibraryObject.objects.create(owner=self.user, objectKind="file", displayName="Original.txt",
            contentType="text/plain", sizeBytes=len(raw), sha256=sha256_bytes(raw), storageKey=key,
            contentGeneration=1, status="ready")
        run, page, call, _operation = self.ready(owner, content)
        self.assertEqual(page["items"][0]["content"], content)
        self.finish(run, call, page)
        self.client.force_login(self.user)
        self.assertEqual(len(self.snapshot(run)["citations"]), 1)

    @override_settings(NOTE_HISTORY_MAX_VERSIONS=1)
    def test_edited_file_preserves_historical_attachment_alias_and_citation(self):
        from django.utils import timezone
        from .deleted_resource_gc import collect_deleted_resource_gc
        from .library_text import save_text
        from .tests import streaming_response_bytes

        content = "Original evidence 资料"
        raw = b"\xef\xbb\xbf" + content.encode() + b"\r\n"
        key = default_storage.save("historical-original.txt", ContentFile(raw))
        owner = UserLibraryObject.objects.create(owner=self.user, objectKind="file", displayName="Original.txt",
            contentType="text/plain", sizeBytes=len(raw), sha256=sha256_bytes(raw), storageKey=key,
            contentGeneration=1, status="ready")
        run, page, call, _operation = self.ready(owner, content)
        self.finish(run, call, page)
        self.client.force_login(self.user)
        citation = self.snapshot(run)["citations"][0]
        source = citation["sourceUrl"]
        detail = self.client.get(source).json()["citation"]
        self.assertEqual(detail["downloadUrl"], source + "/download")
        self.prepare(run, owner)
        link = self.attach(owner)
        assets = f"/api/sessions/{self.session.pk}/assets"
        base = f"/api/library/{owner.pk}"
        urls = {
            f"{base}/preview?attachmentId={link.pk}": raw,
            f"{base}/download?attachmentId={link.pk}": raw,
            detail["previewUrl"]: content.encode(),
            detail["downloadUrl"]: raw,
        }
        save_text(self.user, owner.pk, save_id=uuid4().hex, base_generation=1, text="new body")
        collect_deleted_resource_gc(timezone.now(), dry_run=False)
        self.assertEqual(self.client.get(assets).json()["assets"][0]["materialInputRef"], citation["inputRef"])
        self.assertEqual(streaming_response_bytes(self.client.get(f"{base}/download")), b"\xef\xbb\xbfnew body")
        for path, body in urls.items():
            with self.subTest(path=path):
                result = self.client.get(path)
                self.assertEqual(result.status_code, 200)
                self.assertEqual("attachment" in result["Content-Disposition"], "/download" in path)
                self.assertEqual(streaming_response_bytes(result), body)
        for query in ("attachmentId=", "attachment_id=wrong", "attachmentId=a&attachmentId=b"):
            self.assertEqual(self.client.get(f"{base}/preview?{query}").status_code, 400)
        self.assertEqual(self.client.get(f"{base}/preview?attachmentId=missing").status_code, 404)
        self.assertEqual(self.client.get(f"/api/library/{self.note.pk}/download?attachmentId={link.pk}").status_code, 404)
        self.client.force_login(self.other)
        for path in urls:
            self.assertEqual(self.client.get(path).status_code, 404)
        self.client.force_login(self.user)
        WorkspaceMembership.objects.filter(user=self.user, workspace=self.workspace).delete()
        for path in urls:
            self.assertEqual(self.client.get(path).status_code, 404)

    def test_historical_attachment_rejects_wrong_digest_and_missing_version(self):
        from .library_text import save_text
        from .models import SessionCitationProjection

        raw = b"original"
        key = default_storage.save("historical.txt", ContentFile(raw))
        owner = UserLibraryObject.objects.create(owner=self.user, objectKind="file", displayName="File.txt",
            contentType="text/plain", sizeBytes=len(raw), sha256=sha256_bytes(raw), storageKey=key,
            contentGeneration=1, status="ready")
        link = self.attach(owner)
        citation = SessionCitationProjection.objects.create(
            citationId="citation:raw", workspace=self.workspace, session=self.session, agent_run=self.new_run(),
            sequence=1, inputRef=link.pk, ownerRef=owner.pk, ownerKind="userLibraryObject",
            ownerGeneration=1, displayName=owner.displayName, evidenceKind="userProvided",
            ownerSha256=owner.sha256, sourceToolCallId="cite-call", locator={"startLine": 1, "endLine": 1},
        )
        save_text(self.user, owner.pk, save_id=uuid4().hex, base_generation=1, text="edited")
        self.client.force_login(self.user)
        url = f"/api/library/{owner.pk}/download?attachmentId={link.pk}"
        source = f"/api/citations/{citation.pk}"
        from .tests import streaming_response_bytes
        self.assertEqual(streaming_response_bytes(self.client.get(source + "/preview")), raw)
        wrong_digest = sha256_bytes(b"unproven")
        SessionAssetLink.objects.filter(pk=link.pk).update(capturedSha256=wrong_digest)
        SessionCitationProjection.objects.filter(pk=citation.pk).update(ownerSha256=wrong_digest)
        for path in (url, source + "/preview", source + "/download"):
            self.assertEqual(self.client.get(path).status_code, 409)
        SessionAssetLink.objects.filter(pk=link.pk).update(capturedSha256=owner.sha256)
        SessionCitationProjection.objects.filter(pk=citation.pk).update(ownerSha256=owner.sha256)
        owner.noteRevisions.filter(generation=1).delete()
        for path in (url, source + "/preview", source + "/download"):
            self.assertEqual(self.client.get(path).status_code, 409)

    def long_note_page(self):
        note = self.new_note("Versioned", "正文😀" * 20000)
        run, page, call, operation = self.ready(note, note.noteHead.markdown)
        self.finish(run, call, page)
        self.assertIsNotNone(page["page"]["nextCursor"])
        return note, run, page, operation

    def assert_old_content_rejected(self, run, page, operation, code):
        for name, arguments in (("read_material", {"cursor": page["page"]["nextCursor"]}),
                                ("get_operation", {"operation_id": operation})):
            with self.subTest(tool=name), self.assertRaises(KnowledgeError) as caught:
                self.invoke(run, name, arguments)
            self.assertEqual(caught.exception.code, code)

    def test_note_update_revokes_old_result_operation_and_citation_preview(self):
        note, run, page, operation = self.long_note_page()
        self.client.force_login(self.user)
        citation = self.snapshot(run)["citations"][0]
        save_note(self.user, note.pk, save_id=uuid4().hex, base_generation=note.contentGeneration,
                  display_name=note.displayName, markdown="new version")
        self.assert_old_content_rejected(run, page, operation, "stale_generation")
        response = self.client.get(citation["sourceUrl"] + "/preview")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["error"], "citation_source_stale")

    def test_deleted_and_restored_note_does_not_reauthorize_the_old_result(self):
        note, run, page, operation = self.long_note_page()
        self.client.force_login(self.user)
        citation = self.snapshot(run)["citations"][0]
        old_ref = page["items"][0]["inputRef"]
        tombstone_stored_object(note, deleted_by=self.user)
        self.assert_old_content_rejected(run, page, operation, "asset_removed")
        self.assertEqual(self.client.get(citation["sourceUrl"] + "/preview").status_code, 404)
        response = self.client.post(f"/api/library/{note.pk}/restore")
        self.assertEqual(response.status_code, 200, response.content)
        self.assert_old_content_rejected(run, page, operation, "stale_generation")
        note.refresh_from_db()
        self.assertNotEqual(library_descriptor(run, note)["inputRef"], old_ref)
        self.assertEqual(self.client.get(citation["sourceUrl"] + "/preview").status_code, 409)

    def separate_run(self, user):
        session = create_session(workspace=self.workspace, owner=user)
        run = AgentRun.objects.create(workspace=self.workspace, session=session, user=user,
                                      modelConfig=self.model, prompt="Other content reader")
        with transaction.atomic():
            create_agent_run_authorization(run, image_digest="sha256:" + "a" * 64, personal_library=True)
        return run

    def test_result_scope_is_current_run_authority_not_a_session_or_cross_user_grant(self):
        _note, run, page, operation = self.long_note_page()
        continuation = {"cursor": page["page"]["nextCursor"]}
        no_scope = self.new_run(personal=False)
        with self.assertRaises(KnowledgeError) as denied:
            self.invoke(no_scope, "read_material", continuation)
        self.assertEqual(denied.exception.code, "material_result_not_authorized")
        other_session = self.separate_run(self.user)
        WorkspaceMembership.objects.create(workspace=self.workspace, user=self.other, role="member")
        other_user = self.separate_run(self.other)
        for reader in (other_session, other_user):
            with self.subTest(user=reader.user_id), self.assertRaises(KnowledgeError) as denied:
                self.invoke(reader, "read_material", continuation)
            self.assertEqual(denied.exception.code, "material_result_not_authorized")
            with self.assertRaises(KnowledgeError) as denied:
                self.invoke(reader, "get_operation", {"operation_id": operation})
            self.assertEqual(denied.exception.code, "material_operation_not_found")
        with self.assertRaises(KnowledgeError) as denied:
            self.invoke(other_user, "read_material", {"input_ref": page["items"][0]["inputRef"]})
        self.assertEqual(denied.exception.code, "asset_unavailable")
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(f"/api/sessions/{run.session_id}/agent-runs/{run.pk}/citations").status_code, 404)
        WorkspaceMembership.objects.filter(workspace=self.workspace, user=self.user).delete()
        with self.assertRaises(platform_mcp.CredentialRejected):
            self.invoke(run, "read_material", continuation)
