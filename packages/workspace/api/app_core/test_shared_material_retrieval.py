import json
from uuid import uuid4
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.db import transaction
from django.test import TestCase

from . import platform_mcp
from .agent_run_authorization_factory import create_agent_run_authorization
from .assets import captured_input_fields, store_bytes, tombstone_stored_object
from .material_access import MaterialAccessContext
from .material_contract import KnowledgeError, sha256_bytes
from .material_identity import representation_id
from .models import (AgentRun, DerivedRepresentation, KnowledgeSegment, MaterialProcessingTask,
                     ProcessingSpecification, SessionAssetLink, SessionEvent, Source, SourceGrant,
                     SourceObject, WorkspaceGroup, WorkspaceMembership)
from .session_event import rebuild_agent_run_citation_projection
from .test_personal_library_materials import PersonalLibraryMaterialFixture


class SharedMaterialRetrievalTests(PersonalLibraryMaterialFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.membership = WorkspaceMembership.objects.get(workspace=self.workspace, user=self.user)
        self.membership.role = "member"
        self.membership.save(update_fields=["role"])
        self.group = WorkspaceGroup.objects.create(workspace=self.workspace, name="Allowed", createdBy=self.user)
        self.group.members.add(self.membership)
        self.source = self.new_source("Selected")
        self.grant = self.grant_source(self.source)
        self.run = self.shared_run(self.source)
        self.spec = ProcessingSpecification.objects.create(specDigest=self.access(self.run).spec_digest,
                                                           payload=self.access(self.run).processing_specification)

    def new_source(self, name):
        return Source.objects.create(workspace=self.workspace, sourceType="fileTree", name=name,
                                     status="ready", createdBy=self.user)

    def grant_source(self, source):
        return SourceGrant.objects.create(workspace=self.workspace, source=source, workspaceGroup=self.group,
                                          accessLevel="read", createdBy=self.user)

    def shared_run(self, *sources, personal=True):
        run = AgentRun.objects.create(workspace=self.workspace, session=self.session, user=self.user,
                                      modelConfig=self.model, prompt="Use selected sources")
        with transaction.atomic():
            create_agent_run_authorization(run, image_digest="sha256:" + "a" * 64, personal_library=personal,
                                           shared_source_ids=[source.pk for source in sources])
        return run

    def file(self, name, text="共享材料", source=None, mime="text/plain"):
        metadata = store_bytes(text.encode(), "sources", name, mime)
        metadata.pop("safeFilename")
        return SourceObject.objects.create(workspace=self.workspace, source=source or self.source,
            objectType="file", displayPath=name, sourceVersion=metadata["sha256"], status="ready", **metadata)

    def attach_source(self, owner):
        return SessionAssetLink.objects.create(workspace=self.workspace, session=self.session, attachedBy=self.user,
            sourceObject=owner, capturedDisplayName=owner.displayName, capturedContentType=owner.contentType,
            **captured_input_fields(owner))

    def update_file(self, owner, text):
        stored = store_bytes(text.encode(), "sources", owner.displayName, owner.contentType)
        for name in ("storageKey", "sha256", "sizeBytes"):
            setattr(owner, name, stored[name])
        owner.contentGeneration += 1
        owner.sourceVersion = owner.sha256
        owner.save(update_fields=["storageKey", "sha256", "sizeBytes", "sourceVersion", "contentGeneration", "updatedAt"])
        self.index(owner, text)

    def index(self, owner, text="共享材料"):
        identity = {"ownerKind": "sourceObject", "ownerId": owner.pk,
                    "generation": owner.contentGeneration, "sha256": owner.sha256}
        key = representation_id(identity, self.spec.pk)
        canonical = store_bytes(text.encode(), "test-canonical", "canonical.md", "text/markdown")
        representation = DerivedRepresentation.objects.create(representationId=key, ownerKind="sourceObject",
            ownerId=owner.pk, ownerContentGeneration=owner.contentGeneration, ownerSha256=owner.sha256,
            processingSpecification=self.spec, pageCount=1, canonicalTextKey=canonical["storageKey"],
            canonicalTextSizeBytes=canonical["sizeBytes"], canonicalTextSha256=canonical["sha256"], manifest={"pages": []})
        KnowledgeSegment.objects.create(segmentId="segment:" + sha256_bytes(key.encode())[7:],
            representation=representation, ordinal=0, boundedText=text, textSha256=canonical["sha256"],
            locator={"kind": "textSpan", "startByte": 0, "endByte": canonical["sizeBytes"],
                     "startLine": 1, "endLine": 1, "pageStart": 1, "pageEnd": 1})
        return representation

    def tool(self, name, args=None, *, run=None, save=False):
        run = run or self.run
        access = self.access(run)
        context = MaterialAccessContext(run.pk, access.authorization_digest, access.processing_specification, access.spec_digest)
        args = args or {}
        call_id = None
        if save:
            call_id = uuid4().hex
            self.event(run, "tool_call", {"providerId": "workspace.materials", "toolName": name,
                                          "callId": call_id, "normalizedInput": args})
        marker = platform_mcp.request_call_id.set(call_id)
        try:
            return platform_mcp.execute_tool(context, name, args), call_id
        finally:
            platform_mcp.request_call_id.reset(marker)

    def event(self, run, event_type, payload):
        sequence = SessionEvent.objects.filter(session=self.session).count() + 1
        return SessionEvent.objects.create(eventId=uuid4().hex, workspace=self.workspace, session=self.session,
            agent_run=run, sequence=sequence, agent_run_sequence=sequence,
            projects_to_agent_run_stream=True, createdAtMs=sequence,
            payload={"type": event_type, "turnId": run.turn_id, "payload": payload})

    def test_all_is_explicit_and_reuses_a_captured_attachment_ref(self):
        attached = self.file("Already attached.txt")
        self.index(attached)
        link = self.attach_source(attached)
        ordinary = self.file("Discoverable.txt")
        self.index(ordinary)
        unrelated = self.new_source("Even readable sources need to be selected")
        self.grant_source(unrelated)
        self.index(self.file("Never selected.txt", source=unrelated))
        run = self.shared_run(self.source, personal=False)
        listed, _ = self.tool("list_materials", run=run)
        self.assertCountEqual([(item["objectRef"], item["sources"]) for item in listed["items"]],
            [(attached.pk, ["attached", "shared"]), (ordinary.pk, ["shared"])])
        self.assertIn(link.pk, [item["inputRef"] for item in listed["items"]])
        search, _ = self.tool("search_materials", {"query": "共享"}, run=run)
        self.assertEqual(search["coverage"]["totalMaterials"], 2)
        self.assertTrue(search["coverage"]["complete"])
        self.assertCountEqual([(hit["ownerRef"], hit["inputRef"] == link.pk) for hit in search["hits"]],
                              [(attached.pk, True), (ordinary.pk, False)])
        only_attachment, _ = self.tool("search_materials", {"query": "共享", "scope": "attached"}, run=run)
        self.assertEqual([hit["inputRef"] for hit in only_attachment["hits"]], [link.pk])
        historical, _ = self.tool("list_materials", run=self.new_run(personal=False))
        self.assertEqual([item["inputRef"] for item in historical["items"]], [link.pk])

    def test_all_replaces_an_outdated_shared_capture_but_other_invalid_captures_fail(self):
        attached = self.file("Captured shared.txt", "before")
        self.index(attached, "before")
        old = self.attach_source(attached)
        another_source = self.new_source("Readable but unselected")
        self.grant_source(another_source)
        independent = self.file("Independent capture.txt", "independent", source=another_source)
        self.index(independent, "independent")
        self.attach_source(independent)
        run = self.shared_run(self.source, personal=False)

        self.update_file(attached, "after change")
        listed, _ = self.tool("list_materials", run=run)
        current = next(item["inputRef"] for item in listed["items"] if item["objectRef"] == attached.pk)
        self.assertNotEqual(current, old.pk)
        results, _ = self.tool("search_materials", {"query": "after"}, run=run)
        self.assertEqual([hit["inputRef"] for hit in results["hits"]], [current])
        read, _ = self.tool("read_material", {"input_ref": current, "delivery": "content"}, run=run)
        self.assertEqual(read["items"][0]["content"], "after change")
        for tool, arguments in (
            ("read_material", {"input_ref": old.pk, "delivery": "content"}),
            ("list_materials", {"scope": "attached"}),
            ("search_materials", {"query": "before", "input_refs": [old.pk]}),
        ):
            with self.subTest(tool=tool), self.assertRaisesRegex(KnowledgeError, "stale_generation"):
                self.tool(tool, arguments, run=run)

        self.update_file(independent, "different")
        for tool, arguments in (("list_materials", {}), ("search_materials", {"query": "after"})):
            with self.subTest(tool=tool), self.assertRaisesRegex(KnowledgeError, "stale_generation"):
                self.tool(tool, arguments, run=run)

    def test_exact_version_and_permission_are_required_for_content_and_replay(self):
        owner = self.file("Shared")
        self.index(owner)
        listed, _ = self.tool("list_materials", {"query": "Shared"})
        ref = listed["items"][0]["inputRef"]
        self.assertFalse(listed["items"][0]["canFetchOriginal"])
        args = {"input_ref": ref, "delivery": "content"}
        read, _ = self.tool("read_material", args, save=True)
        item = read["items"][0]
        self.assertEqual((item["content"], item["ownerRef"], item["evidenceKind"], item["citationAllowed"]),
                         ("共享材料", owner.pk, "workspaceSource", True))
        replay = {"result_ref": read["resultRef"], "cursor": "0:0"}
        self.assertEqual(self.tool("read_material_result", replay)[0]["items"], read["items"])
        with self.assertRaises(KnowledgeError):
            self.tool("read_material_result", replay, run=self.new_run())
        SourceObject.objects.filter(pk=owner.pk).update(sizeBytes=owner.sizeBytes + 1)
        with self.assertRaises(KnowledgeError):
            self.tool("read_material", args)
        SourceObject.objects.filter(pk=owner.pk).update(sizeBytes=owner.sizeBytes)
        self.grant.delete()
        for name, arguments in (("read_material", args), ("read_material_result", replay)):
            with self.subTest(tool=name), self.assertRaises(KnowledgeError):
                self.tool(name, arguments)

    def test_citation_preview_rechecks_the_shared_ref_and_original_run_authority(self):
        text = "共享引用"
        owner = self.file("Citation.txt", text)
        self.index(owner, text)
        result, call_id = self.tool("search_materials", {"query": "引用"}, save=True)
        self.assertTrue(result["hits"][0]["citationAllowed"])
        self.event(self.run, "tool_result", {"toolName": "search_materials", "callId": call_id,
            "resultState": "successWithOutput", "outputComplete": True, "modelContent": json.dumps(result)})
        self.assertEqual(len(rebuild_agent_run_citation_projection(self.run)), 1)
        citation_id = result["citationIds"][0]
        detail_url = f"/api/citations/{citation_id}"
        url = f"{detail_url}/preview"
        run_url = f"/api/sessions/{self.session.pk}/agent-runs/{self.run.pk}/citations"
        transcript_url = f"/api/sessions/{self.session.pk}/transcript/citations?sequence=1"
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(detail_url).json()["citation"]["citationId"], citation_id)
        self.assertEqual(self.client.get(run_url).json()["citations"][0]["citationId"], citation_id)
        self.assertEqual(self.client.get(transcript_url).json()["bindings"][0]["snapshot"]["citations"][0]["citationId"], citation_id)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)

        async def read_preview():
            return b"".join([chunk async for chunk in response.streaming_content])

        self.assertEqual(async_to_sync(read_preview)(), text.encode())
        SourceObject.objects.filter(pk=owner.pk).update(sizeBytes=owner.sizeBytes + 1)
        self.assertEqual(self.client.get(url).status_code, 409)
        self.assertEqual(self.client.get(detail_url).status_code, 404)
        self.assertEqual(self.client.get(run_url).json()["citations"], [])
        self.grant.delete()
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(detail_url).status_code, 404)
        self.assertEqual(self.client.get(transcript_url).json()["bindings"][0]["snapshot"]["citations"], [])
        self.assertEqual(len(rebuild_agent_run_citation_projection(self.run)), 1)

    def test_citation_rechecks_shared_access_when_search_returns_the_attachment_alias(self):
        owner = self.file("Shared attachment.txt")
        self.index(owner)
        link = self.attach_source(owner)
        self.run = self.shared_run(self.source)
        args = {"query": "共享", "scope": "all"}
        result, call_id = self.tool("search_materials", args, save=True)
        self.assertEqual(result["hits"][0]["inputRef"], link.pk)
        self.event(self.run, "tool_result", {"toolName": "search_materials", "callId": call_id,
            "resultState": "successWithOutput", "outputComplete": True, "modelContent": json.dumps(result)})
        citation_id = result["citationIds"][0]
        detail_url = f"/api/citations/{citation_id}"
        snapshot_url = f"/api/sessions/{self.session.pk}/agent-runs/{self.run.pk}/citations"
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(snapshot_url).json()["citations"][0]["citationId"], citation_id)
        self.assertEqual(self.client.get(detail_url).status_code, 200)
        self.grant.delete()
        self.assertEqual(self.client.get(snapshot_url).json()["citations"], [])
        self.assertEqual(self.client.get(detail_url).status_code, 404)

    def test_revocation_refreshes_search_cursor_and_denies_saved_empty_metadata(self):
        files = [self.file(f"Shared {index}.txt") for index in range(2)]
        for owner in files:
            self.index(owner)
        self.run = self.shared_run(self.source, personal=False)
        first, _ = self.tool("search_materials", {"query": "共享", "limit": 1})
        self.assertIsNotNone(first["nextSearchCursor"])
        empty, _ = self.tool("search_materials", {"query": "nothing"}, save=True)
        self.assertEqual((empty["hits"], empty["coverage"]["totalMaterials"]), ([], 2))
        listed, _ = self.tool("list_materials", {"query": "Shared", "limit": 1})
        self.assertIsNotNone(listed["nextCursor"])
        ref = listed["items"][0]["inputRef"]
        selected_empty, _ = self.tool("search_materials", {"query": "nothing", "input_refs": [ref]}, save=True)
        self.assertEqual((selected_empty["hits"], selected_empty["coverage"]["totalMaterials"]), ([], 1))
        self.grant.delete()
        with self.assertRaisesRegex(KnowledgeError, "material_list_refresh_required"):
            self.tool("list_materials", {"query": "Shared", "limit": 1, "cursor": listed["nextCursor"]})
        second, _ = self.tool("search_materials", {"query": "共享", "limit": 1, "cursor": first["nextSearchCursor"]})
        self.assertEqual((second["hits"], second["coverage"]["totalMaterials"]), ([], 0))
        self.assertTrue(second["coverage"]["refreshRequired"])
        for saved in (empty, selected_empty):
            with self.subTest(result=saved["resultRef"]), self.assertRaises(KnowledgeError):
                self.tool("read_material_result", {"result_ref": saved["resultRef"], "cursor": "0:0"})

    def test_revocation_denies_the_replay_of_empty_search_through_an_attachment_ref(self):
        owner = self.file("Also attached.txt")
        self.index(owner)
        link = self.attach_source(owner)
        self.run = self.shared_run(self.source)
        saved, _ = self.tool("search_materials", {"query": "nothing", "input_refs": [link.pk]}, save=True)
        self.assertEqual((saved["hits"], saved["coverage"]["totalMaterials"]), ([], 1))
        replay = {"result_ref": saved["resultRef"], "cursor": "0:0"}
        self.assertEqual(self.tool("read_material_result", replay)[0]["coverage"], saved["coverage"])
        self.grant.delete()
        with self.assertRaisesRegex(KnowledgeError, "access_revoked"):
            self.tool("read_material_result", replay)

    def test_deleted_shared_file_refreshes_cursor_and_cannot_be_relisted_or_read(self):
        for index in range(2):
            self.index(self.file(f"Shared {index}.txt"))
        file = self.file("To delete.txt")
        self.index(file)
        first, _ = self.tool("search_materials", {"query": "共享", "limit": 1})
        listed, _ = self.tool("list_materials", {"query": "To delete"})
        ref = listed["items"][0]["inputRef"]
        tombstone_stored_object(file, deleted_by=self.user)
        second, _ = self.tool("search_materials", {"query": "共享", "limit": 10, "cursor": first["nextSearchCursor"]})
        self.assertNotIn(file.pk, [hit["ownerRef"] for hit in second["hits"]])
        self.assertEqual(second["coverage"]["totalMaterials"], 3)
        self.assertTrue(second["coverage"]["refreshRequired"])
        with self.assertRaises(KnowledgeError):
            self.tool("read_material", {"input_ref": ref, "delivery": "content"})

    def test_current_processing_failures_and_unsupported_inputs_keep_search_incomplete(self):
        self.run = self.shared_run(self.source, personal=False)
        filed = self.file("Indexed.txt")
        self.index(filed)
        self.file("Unsupported.zip", mime="application/zip")
        too_large = self.file("Too large.txt")
        max_input_bytes = self.access(self.run).processing_specification["options"]["maxInputBytes"]
        SourceObject.objects.filter(pk=too_large.pk).update(sizeBytes=max_input_bytes + 1)
        failed = self.file("Failed.txt")
        identity = {"ownerKind": "sourceObject", "ownerId": failed.pk,
                    "generation": failed.contentGeneration, "sha256": failed.sha256}
        MaterialProcessingTask.objects.create(representationId=representation_id(identity, self.spec.pk),
            processingSpecification=self.spec.payload, executionBackend="platform", status="failed",
            errorCode="material_processor_failed", payload={"schema": "workspace.material.processing.v1",
                "specDigest": self.spec.pk, "inputIdentity": identity, "sizeBytes": failed.sizeBytes})

        results, _ = self.tool("search_materials", {"query": "共享"})
        self.assertEqual([hit["ownerRef"] for hit in results["hits"]], [filed.pk])
        self.assertEqual(results["coverage"], {"totalMaterials": 4, "indexedMaterials": 1,
            "searchedMaterials": 1, "unprocessedMaterials": 0, "failedMaterials": 1,
            "unsupportedMaterials": 2, "complete": False, "refreshRequired": False})
        self.assertEqual(results["operations"], [])
        self.assertCountEqual([item["errorCode"] for item in results["processingFailures"]],
            ["material_input_too_large", "material_format_unsupported", "material_processor_failed"])

    def test_preparation_is_bounded_and_operation_uses_current_grant(self):
        for index in range(21):
            self.file(f"Unprocessed {index}.txt")
        unselected = self.new_source("Readable but unselected")
        self.grant_source(unselected)
        self.file("Not admitted.txt", source=unselected)
        with patch("app_core.note_content.StoredObject.open", side_effect=AssertionError("read original")):
            first, _ = self.tool("search_materials", {"query": "共享"})
            self.assertEqual(first["coverage"]["unprocessedMaterials"], 22)
            self.assertEqual(len(first["operations"]), 20)
            self.assertIsNotNone(first["processingCursor"])
            second, _ = self.tool("search_materials", {"query": "共享", "processing_cursor": first["processingCursor"]})
            self.assertEqual(len(second["operations"]), 2)
            self.assertIsNone(second["processingCursor"])
        self.assertEqual(MaterialProcessingTask.objects.count(), 22)
        operation = next(item for item in second["operations"] if item["inputRef"].startswith("shared:"))
        args = {"operation_id": operation["operationId"]}
        self.assertEqual(self.tool("get_operation", args)[0], operation)
        self.grant.delete()
        for tool in ("get_operation", "cancel_operation"):
            with self.subTest(tool=tool), self.assertRaises(KnowledgeError):
                self.tool(tool, args)
