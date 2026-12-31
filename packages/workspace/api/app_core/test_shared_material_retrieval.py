from io import StringIO
import json
import re
from uuid import uuid4
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.core.management import call_command
from django.db import connection, transaction
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from . import platform_mcp
from .agent_run_authorization_factory import create_agent_run_authorization
from .assets import captured_input_fields, store_bytes, tombstone_stored_object
from .material_access import MaterialAccessContext
from .material_contract import KnowledgeError, sha256_bytes
from .material_identity import representation_id
from .material_block_index import index_verified_text
from .material_search_index import mark_search_chunks_published, store_search_segments
from .models import (AgentRun, DerivedRepresentation, KnowledgeSegment, MaterialProcessingTask,
                     ProcessingSpecification, SessionAssetLink, SessionEvent, Source, SourceGrant,
                     SourceObject, UserLibraryObject, WorkspaceGroup, WorkspaceMembership)
from .session_event import rebuild_agent_run_citation_projection
from .test_personal_library_materials import PersonalLibraryMaterialFixture


class SharedMaterialFixture:
    def new_source(self, name):
        return Source.objects.create(workspace=self.workspace, sourceType="fileTree", name=name,
                                     status="ready", createdBy=self.user)

    def grant_source(self, source):
        return SourceGrant.objects.create(workspace=self.workspace, source=source, workspaceGroup=self.group,
                                          accessLevel="read", createdBy=self.user)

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

    def index(self, owner, text="共享材料", *, legacy=False, pages=()):
        kind = "userLibraryObject" if isinstance(owner, UserLibraryObject) else "sourceObject"
        identity = {"ownerKind": kind, "ownerId": owner.pk,
                    "generation": owner.contentGeneration, "sha256": owner.sha256}
        key = representation_id(identity, self.spec.pk)
        canonical = store_bytes(text.encode(), "test-canonical", "canonical.md", "text/markdown")
        representation = DerivedRepresentation.objects.create(representationId=key, ownerKind=kind,
            ownerId=owner.pk, ownerContentGeneration=owner.contentGeneration, ownerSha256=owner.sha256,
            processingSpecification=self.spec, pageCount=len(pages), canonicalTextKey=canonical["storageKey"],
            canonicalTextSizeBytes=canonical["sizeBytes"], canonicalTextSha256=canonical["sha256"], manifest={"pages": list(pages)})
        index_verified_text(representation, text.encode())
        store_search_segments(representation, [dict(
            segmentId="segment:" + sha256_bytes(key.encode())[7:],
            ordinal=0, boundedText=text, textSha256=canonical["sha256"],
            locator={"kind": "textSpan", "startByte": 0, "endByte": canonical["sizeBytes"],
                     "startLine": 1, "endLine": 1, "pageStart": 1, "pageEnd": 1},
        )])
        if not legacy:
            mark_search_chunks_published(key)
        return representation


class SharedMaterialRetrievalTests(SharedMaterialFixture, PersonalLibraryMaterialFixture, TestCase):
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

    def shared_run(self, *sources, personal=True):
        run = AgentRun.objects.create(workspace=self.workspace, session=self.session, user=self.user,
                                      modelConfig=self.model, prompt="Use selected sources")
        with transaction.atomic():
            create_agent_run_authorization(run, image_digest="sha256:" + "a" * 64, personal_library=personal,
                                           shared_source_ids=[source.pk for source in sources])
        return run

    def tool(self, name, args=None, *, run=None, save=False, call_id=None):
        run = run or self.run
        access = self.access(run)
        context = MaterialAccessContext(run.pk, access.authorization_digest, access.processing_specification, access.spec_digest)
        args = args or {}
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

    @override_settings(MATERIAL_BM25_ENABLED=False)
    def test_reindex_keeps_old_citations_and_publishes_exact_cross_page_evidence(self):
        owner = self.file("Cross-page source.txt")
        first, second = "共同段首甲", "乙共同段尾。"
        representation = self.index(owner, first, legacy=True)
        initial_segment = representation.segments.get()
        canonical = b"# Cross-page source\n\n"
        pages = []
        for page, body in enumerate((first, second), 1):
            canonical += f"## Page {page}\n\n".encode()
            encoded = body.encode()
            start, line = len(canonical), canonical.count(b"\n") + 1
            canonical += encoded
            pages.append({
                "canonicalStartByte": start, "canonicalEndByte": len(canonical),
                "canonicalStartLine": line, "canonicalEndLine": line,
                "pageText": {"schema": "knowledge.page_text.v1", "page": page, "route": "nativeText",
                             "widthMillipoints": 1000, "heightMillipoints": 1000, "text": body,
                             "textSha256": sha256_bytes(encoded), "spans": [{"text": body, "bbox": [0, 0, 10000, 10000]}]},
            })
            canonical += b"\n\n"
        stored = store_bytes(canonical, "test-canonical", "cross-page.md", "text/markdown")
        representation.canonicalTextKey = stored["storageKey"]
        representation.canonicalTextSha256 = stored["sha256"]
        representation.canonicalTextSizeBytes = stored["sizeBytes"]
        representation.canonicalIndex.delete()
        representation.pageCount = 2
        representation.manifest = {"schema": "knowledge.derived_manifest.v1", "pageCount": 2, "pages": pages}
        representation.save()
        representation.canonicalBlocks.all().delete()
        index_verified_text(representation, canonical)
        identity_fields = ["ownerKind", "ownerId", "ownerContentGeneration", "ownerSha256",
                           "processingSpecification_id", "canonicalTextKey", "canonicalTextSha256", "manifest"]
        before_identity = tuple(getattr(representation, field) for field in identity_fields)

        def locator(page):
            number = page["pageText"]["page"]
            return {"kind": "textSpan", "startByte": page["canonicalStartByte"], "endByte": page["canonicalEndByte"],
                    "startLine": page["canonicalStartLine"], "endLine": page["canonicalEndLine"],
                    "pageStart": number, "pageEnd": number}

        initial_segment.locator = locator(pages[0])
        initial_segment.save()
        second_segment = KnowledgeSegment.objects.create(
            representation=representation, ordinal=1, boundedText=second,
            segmentId="segment:sha256:" + "f" * 64, textSha256=sha256_bytes(second.encode()), locator=locator(pages[1]),
        )
        query = {"query": "共同", "limit": 1}
        before, call_id = self.tool("search_materials", query, save=True)
        self.assertIsNotNone(before["page"]["nextCursor"])
        self.event(self.run, "tool_result", {"toolName": "search_materials", "callId": call_id,
            "resultState": "successWithOutput", "outputComplete": True, "modelContent": json.dumps(before)})
        self.assertEqual(len(rebuild_agent_run_citation_projection(self.run)), 1)

        with patch.object(KnowledgeSegment.objects, "bulk_create", side_effect=RuntimeError("insert interrupted")):
            with self.assertRaisesRegex(RuntimeError, "insert interrupted"):
                call_command("reindex_material_search", representation_ids=[representation.pk], stdout=StringIO())
        representation.refresh_from_db()
        self.assertIsNone(representation.searchChunkedAt)
        self.assertCountEqual(representation.segments.values_list("pk", flat=True), [initial_segment.pk, second_segment.pk])

        output = StringIO()
        call_command("reindex_material_search", representation_ids=[representation.pk], stdout=output)
        self.assertIn("rebuilt=1 failed=0 remaining=0", output.getvalue())
        representation.refresh_from_db()
        self.assertIsNotNone(representation.searchChunkedAt)
        self.assertEqual(tuple(getattr(representation, field) for field in identity_fields), before_identity)
        segment = representation.segments.get()
        self.assertEqual(segment.boundedText, f"{first}\n{second}")
        self.assertNotIn(segment.pk, (initial_segment.pk, second_segment.pk))
        output = StringIO()
        call_command("reindex_material_search", representation_ids=[representation.pk], stdout=output)
        self.assertIn("rebuilt=0 failed=0 remaining=0", output.getvalue())

        stale, _ = self.tool("search_materials", {"cursor": before["page"]["nextCursor"]})
        self.assertTrue(stale["coverage"]["refreshRequired"])
        self.assertEqual(stale["hits"], [])

        replay, _ = self.tool("search_materials", query, call_id=call_id)
        self.assertEqual(replay["hits"], before["hits"])
        self.assertEqual(len(rebuild_agent_run_citation_projection(self.run)), 1)
        result, new_call_id = self.tool("search_materials", query, save=True)
        hit, = result["hits"]
        where = hit["locator"]
        delivered = canonical[where["startByte"]:where["endByte"]]
        self.assertEqual(where, {"kind": "textSpan", "pageStart": 1, "pageEnd": 2,
                                 "startByte": pages[0]["canonicalStartByte"], "endByte": pages[1]["canonicalEndByte"],
                                 "startLine": pages[0]["canonicalStartLine"], "endLine": pages[1]["canonicalEndLine"]})
        def unnumbered(item):
            refs = re.findall(r"\[(S[1-9][0-9]*)\]", item["numberedContent"])
            self.assertEqual(len(set(refs)), 2)
            self.assertNotIn("citationRef", item)
            return re.sub(r"\[(?:S[1-9][0-9]*|context)\]", "", item["numberedContent"]).encode()

        self.assertEqual(unnumbered(hit), delivered)
        self.assertEqual(hit["evidenceSha256"], sha256_bytes(delivered))
        self.assertEqual((hit["representationId"], hit["specDigest"], hit["ownerGeneration"]),
                         (representation.pk, self.spec.pk, owner.contentGeneration))
        self.assertTrue(hit["citationAllowed"])
        self.event(self.run, "tool_result", {"toolName": "search_materials", "callId": new_call_id,
            "resultState": "successWithOutput", "outputComplete": True, "modelContent": json.dumps(result)})
        projections = rebuild_agent_run_citation_projection(self.run)
        self.assertEqual(len(projections), 2)
        new_citation = next(row for row in projections if row.sourceToolCallId == new_call_id)
        self.assertEqual((new_citation.locator, new_citation.evidenceSha256), (where, sha256_bytes(delivered)))
        read, _ = self.tool("read_material", hit["readMaterial"])
        self.assertEqual(read["items"][0]["content"].encode(), canonical[where["startByte"]:])
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(f"/api/citations/{before['citationIds'][0]}/preview").status_code, 200)
        self.grant.delete()
        with self.assertRaises(KnowledgeError):
            self.tool("search_materials", query, call_id=call_id)


    def test_shared_line_sentences_are_bound_separately_and_replay_is_stable(self):
        text = "第六章 转专业\n因特殊原因可\n申请转专业。学术学位与专业学位之间\n不得转换。"
        owner = self.file("规定.txt", text)
        self.index(owner, text)
        ref = self.tool("list_materials", {"query": "规定"})[0]["items"][0]["inputRef"]
        args = {"input_ref": ref, "start_line": 2, "max_lines": 3}
        result, call = self.tool("read_material", args, save=True)
        item, = result["items"]
        self.assertNotIn("citationRef", item)
        left, right = re.findall(r"\[(S\d+)\]", item["numberedContent"])
        self.assertNotEqual(left, right)
        with patch("app_core.material_receipts.number_passages", side_effect=AssertionError("re-numbered replay")):
            self.assertEqual(self.tool("read_material", args, call_id=call)[0], result)
        self.event(self.run, "tool_result", {"toolName": "read_material", "callId": call,
            "resultState": "successWithOutput", "outputComplete": True, "modelContent": json.dumps(result)})
        self.client.force_login(self.user)
        url = f"/api/sessions/{self.session.pk}/agent-runs/{self.run.pk}/citations"
        self.assertEqual(len(self.client.get(url).json()["citations"]), 1)
        self.event(self.run, "assistant_message", {"status": "done",
            "modelMarkdown": f"条件[[cite:{left}]]限制[[cite:{right}]]再次[[cite:{left}]]伪造[[cite:S101]]"})
        snap = self.client.get(url).json()
        self.assertEqual(snap, self.client.get(url).json())
        self.assertEqual(snap["schema"], "workspace.citations.v3")
        refs = snap["answer"]["references"]
        self.assertEqual([r["ref"] for r in refs], [left, right])
        by_id = {c["citationId"]: c for c in snap["citations"]}
        for r, first, last, expected in [(refs[0], 2, 3, "因特殊原因可申请转专业。"),
                                         (refs[1], 3, 4, "学术学位与专业学位之间不得转换。")]:
            source = by_id[r["citationId"]]
            self.assertEqual(source["passage"], {"startLine": first, "endLine": last,
                                                  "pageStart": None, "pageEnd": None})
            lines = self.client.get(source["sourceUrl"] + "/passage").json()["lines"]
            self.assertEqual("".join(line["text"][line["highlightStart"]:line["highlightEnd"]]
                                     for line in lines if line["highlightStart"] is not None), expected)
        self.grant.delete()
        self.assertEqual(self.client.get(url).json()["citations"], [])
        self.assertEqual(self.client.get(source["sourceUrl"] + "/passage").status_code, 404)

    def test_dense_sentence_pages_continue_without_attaching_tail_to_previous_ref(self):
        text = "甲。" * 1001
        self.index(self.file("dense.txt", text), text)
        ref = self.tool("list_materials", {"query": "dense"})[0]["items"][0]["inputRef"]
        args = {"input_ref": ref}
        seen, chunks = set(), []
        while True:
            page, _ = self.tool("read_material", args, save=True)
            self.assertLessEqual(len(json.dumps(page, ensure_ascii=False).encode()), 50 * 1024)
            numbered = page["items"][0]["numberedContent"]
            for match in re.finditer(r"\[(S\d+)\](甲。)", numbered):
                self.assertNotIn(match[1], seen)
                seen.add(match[1])
                chunks.append(match[2])
            if not page["page"]["nextCursor"]:
                break
            args = {"cursor": page["page"]["nextCursor"]}
        self.assertEqual("".join(chunks), text)

    def test_synthetic_page_header_cannot_be_highlighted(self):
        text = "## Page 1\n正文。"
        self.index(self.file("header.txt", text), text, pages=[{
            "canonicalStartByte": 10, "canonicalEndByte": len(text.encode()),
            "canonicalStartLine": 2, "canonicalEndLine": 2,
            "pageText": {"page": 1, "route": "nativeText"},
        }])
        ref = self.tool("list_materials", {"query": "header"})[0]["items"][0]["inputRef"]
        result, call = self.tool("read_material", {"input_ref": ref, "max_lines": 1}, save=True)
        self.event(self.run, "tool_result", {"toolName": "read_material", "callId": call,
            "resultState": "successWithOutput", "outputComplete": True, "modelContent": json.dumps(result)})
        self.event(self.run, "assistant_message", {"status": "done",
            "modelMarkdown": "标题[[cite:" + result["items"][0]["citationRef"] + "]]"})
        projected, = rebuild_agent_run_citation_projection(self.run)
        self.assertNotIn("precision", projected.locator)

    def test_shared_list_only_returns_selected_files_and_preserves_attachment_refs(self):
        from .platform_mcp_auth import issue_credential
        from .test_platform_mcp import call_material_tool

        selected = self.file("Selected.txt")
        link = self.attach_source(selected)
        other = self.new_source("Readable but unselected")
        self.grant_source(other)
        self.attach_source(self.file("Outside.txt", source=other))
        self.attach(self.note)
        run = self.shared_run(self.source)
        access = self.access(run)
        context = MaterialAccessContext(run.pk, access.authorization_digest, access.processing_specification, access.spec_digest)
        token = issue_credential(context)["accessToken"]
        args = {"scope": "shared"}
        self.event(run, "tool_call", {"providerId": "workspace.materials", "toolName": "list_materials",
                                      "callId": "list-shared", "normalizedInput": args})
        response = async_to_sync(call_material_tool)(token, "list_materials", args, call_id="list-shared")
        result = response.json()["result"]
        self.assertFalse(result.get("isError"), result)
        listing = result["structuredContent"]
        self.assertEqual(listing["scope"], "shared")
        item, = listing["items"]
        self.assertEqual((item["objectRef"], item["inputRef"]), (selected.pk, link.pk))
        self.assertIn("shared", item["sources"])
        empty, _ = self.tool("list_materials", args, run=self.new_run())
        self.assertEqual(empty["items"], [])

    def test_shared_list_binds_cursor_to_filters_and_current_access(self):
        files = [self.file(f"Policy {i}.txt") for i in range(2)]
        self.file("Unrelated.txt")
        args = {"scope": "shared", "query": "policy", "limit": 1}
        first, _ = self.tool("list_materials", args)
        self.assertIsNotNone(first["nextCursor"])
        continuation = {**args, "cursor": first["nextCursor"]}
        second, _ = self.tool("list_materials", continuation)
        self.assertIsNone(second["nextCursor"])
        self.assertCountEqual([item["objectRef"] for item in first["items"] + second["items"]],
                              [owner.pk for owner in files])
        for change in ({"scope": "all"}, {"query": "other"}):
            with self.assertRaisesRegex(KnowledgeError, "material_list_cursor_invalid"):
                self.tool("list_materials", continuation | change)
        with self.assertRaisesRegex(KnowledgeError, "material_list_arguments_invalid"):
            self.tool("list_materials", args | {"folder": "personal-folder"})
        self.grant.delete()
        with self.assertRaisesRegex(KnowledgeError, "material_list_refresh_required"):
            self.tool("list_materials", continuation)
        refreshed, _ = self.tool("list_materials", args)
        self.assertEqual(refreshed["items"], [])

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
        shared, _ = self.tool("search_materials", {"query": "共享", "scope": "shared"}, run=run)
        self.assertEqual(shared["effectiveScope"], {"selection": "shared", "sources": ["shared"]})
        self.assertCountEqual([hit["ownerRef"] for hit in shared["hits"]], [attached.pk, ordinary.pk])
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
        read, _ = self.tool("read_material", {"input_ref": current}, run=run)
        self.assertEqual(read["items"][0]["content"], "after change")
        for tool, arguments in (
            ("read_material", {"input_ref": old.pk}),
            ("list_materials", {"scope": "attached"}),
            ("search_materials", {"query": "before", "input_refs": [old.pk]}),
        ):
            with self.subTest(tool=tool), self.assertRaisesRegex(KnowledgeError, "stale_generation"):
                self.tool(tool, arguments, run=run)

        self.update_file(independent, "different")
        for tool, arguments in (("list_materials", {}), ("search_materials", {"query": "after"})):
            with self.subTest(tool=tool), self.assertRaisesRegex(KnowledgeError, "stale_generation"):
                self.tool(tool, arguments, run=run)

    def test_exact_version_and_permission_are_required_for_content_and_cursor(self):
        content = "共享材料\n后续"
        owner = self.file("Shared", content)
        representation = self.index(owner, content)
        listed, _ = self.tool("list_materials", {"query": "Shared"})
        ref = listed["items"][0]["inputRef"]
        self.assertFalse(listed["items"][0]["canFetchOriginal"])
        args = {"input_ref": ref, "representation_id": representation.pk, "max_lines": 1}
        read, _ = self.tool("read_material", args, save=True)
        item = read["items"][0]
        self.assertEqual((item["content"], item["ownerRef"], item["evidenceKind"], item["citationAllowed"]),
                         ("共享材料\n", owner.pk, "workspaceSource", True))
        continuation = {"cursor": read["page"]["nextCursor"]}
        self.assertEqual(self.tool("read_material", continuation)[0]["items"][0]["content"], "后续")
        with self.assertRaises(KnowledgeError):
            self.tool("read_material", continuation, run=self.new_run())
        SourceObject.objects.filter(pk=owner.pk).update(sizeBytes=owner.sizeBytes + 1)
        with self.assertRaises(KnowledgeError):
            self.tool("read_material", args)
        SourceObject.objects.filter(pk=owner.pk).update(sizeBytes=owner.sizeBytes)
        self.grant.delete()
        for arguments in (args, continuation):
            with self.subTest(arguments=arguments), self.assertRaises(KnowledgeError):
                self.tool("read_material", arguments)

    def test_search_hit_cannot_read_a_revised_original(self):
        owner = self.file("Replaced", "before version")
        previous = self.index(owner, "before version")
        found, _ = self.tool("search_materials", {"query": "before", "scope": "shared"})
        old_hit, = found["hits"]
        self.assertEqual(old_hit["readMaterial"]["representation_id"], previous.pk)

        self.update_file(owner, "new version")
        with self.assertRaisesRegex(KnowledgeError, "stale_generation"):
            self.tool("read_material", old_hit["readMaterial"])
        current, _ = self.tool("search_materials", {"query": "new", "scope": "shared"})
        hit, = current["hits"]
        with self.assertRaisesRegex(KnowledgeError, "knowledge_representation_binding_mismatch"):
            self.tool("read_material", {**hit["readMaterial"], "representation_id": previous.pk})
        read, _ = self.tool("read_material", hit["readMaterial"])
        self.assertEqual(read["items"][0]["content"], "new version")

    def test_shared_passage_rechecks_source_grant_before_serving_canonical_text(self):
        from .models import SessionCitationProjection
        from .shared_materials import shared_descriptor

        text = "共享资料。"
        owner = self.file("Policy.txt", text)
        representation = self.index(owner, text)
        citation = SessionCitationProjection.objects.create(
            citationId="citation:" + uuid4().hex, workspace=self.workspace, session=self.session, agent_run=self.run,
            sequence=2, inputRef=shared_descriptor(owner)["inputRef"], ownerRef=owner.pk,
            ownerKind="sourceObject", displayName=owner.displayName, evidenceKind="workspaceSource",
            ownerSha256=owner.sha256, ownerGeneration=owner.contentGeneration, representationId=representation.pk,
            specDigest=self.spec.pk, sourceToolCallId="read", evidenceSha256=sha256_bytes(text.encode()),
            locator={**representation.segments.get().locator, "precision": "sentence"})
        url = f"/api/citations/{citation.pk}/passage"
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(url).json()["lines"][0]["text"], text)
        self.grant.delete()
        denied = self.client.get(url)
        self.assertEqual(denied.status_code, 404)
        self.assertEqual(denied.json(), {"error": "citation_source_not_available"})
        self.assertEqual(denied["Cache-Control"], "no-store")

        self.grant_source(self.source)
        alias = self.attach_source(owner)
        citation.inputRef = alias.pk
        citation.agent_run = self.shared_run(self.source)
        citation.save(update_fields=["inputRef", "agent_run"])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.source.status = "processing"
        self.source.save(update_fields=["status"])
        for route in ("passage", "preview"):
            self.assertEqual(self.client.get(f"/api/citations/{citation.pk}/{route}").status_code, 404)

    def test_citation_preview_rechecks_the_shared_ref_and_original_run_authority(self):
        text = "共享引用"
        original = chr(0xFEFF) + "\r\n \t\r\n\n" + text + " \r\n"
        owner = self.file("Citation.txt", original)
        representation = self.index(owner, text)
        prefix = b"# Citation.txt\n\n## Page 1\n\n"
        canonical = store_bytes(prefix + text.encode() + b"\n\n", "test-canonical", "canonical.md", "text/markdown")
        representation.canonicalIndex.delete()
        representation.pageCount = 1
        representation.canonicalTextKey = canonical["storageKey"]
        representation.canonicalTextSizeBytes = canonical["sizeBytes"]
        representation.canonicalTextSha256 = canonical["sha256"]
        representation.manifest = {"pages": [{
            "pageText": {"route": "nativeText", "page": 1}, "canonicalStartLine": 5, "canonicalEndLine": 5,
            "canonicalStartByte": len(prefix), "canonicalEndByte": len(prefix) + len(text.encode()),
        }]}
        representation.save()
        representation.canonicalBlocks.all().delete()
        index_verified_text(representation, prefix + text.encode() + b"\n\n")
        segment = representation.segments.get()
        segment.locator.update(startLine=5, endLine=5, startByte=len(prefix), endByte=len(prefix) + len(text.encode()))
        segment.save(update_fields=["locator"])
        result, call_id = self.tool("search_materials", {"query": "引用"}, save=True)
        self.assertTrue(result["hits"][0]["citationAllowed"])
        event = self.event(self.run, "tool_result", {"toolName": "search_materials", "callId": call_id,
            "resultState": "successWithOutput", "outputComplete": True, "modelContent": json.dumps(result)})
        self.assertEqual(len(rebuild_agent_run_citation_projection(self.run)), 1)
        citation_id = result["citationIds"][0]
        detail_url = f"/api/citations/{citation_id}"
        url = f"{detail_url}/preview"
        run_url = f"/api/sessions/{self.session.pk}/agent-runs/{self.run.pk}/citations"
        transcript_url = f"/api/sessions/{self.session.pk}/transcript/citations?sequence={event.sequence}"
        final = self.event(self.run, "assistant_message", {"modelMarkdown": "引用[[cite:S101]]", "status": "done"})
        expected = {"sourceSequence": str(final.sequence),
                    "references": [{"ref": "S101", "citationId": citation_id, "number": 1}]}
        self.client.force_login(self.user)
        with CaptureQueriesContext(connection) as queries:
            detail = self.client.get(detail_url)
        self.assertEqual(detail.status_code, 200)
        self.assertFalse(any('"manifest"' in query["sql"] for query in queries))
        citation = detail.json()["citation"]
        self.assertEqual(citation["citationId"], citation_id)
        self.assertTrue(citation["inputRef"].startswith("shared:"))
        self.assertEqual(citation["evidenceKind"], "workspaceSource")
        self.assertEqual(citation["originLabel"], "Selected")
        self.assertEqual(citation["locator"], {"startLine": 4, "endLine": 4})
        self.assertEqual(detail["Cache-Control"], "no-store")
        self.source.name = "Renamed Source"
        self.source.save(update_fields=["name"])
        self.assertEqual(self.client.get(detail_url).json()["citation"]["originLabel"], "Renamed Source")
        bound = self.client.get(run_url).json()["citations"][0]
        self.assertEqual(bound["citationId"], citation_id)
        self.assertEqual(bound["passage"], {"startLine": 5, "endLine": 5, "pageStart": 1, "pageEnd": 1})
        passage = self.client.get(f"{detail_url}/passage")
        self.assertEqual(passage.status_code, 200, passage.content)
        self.assertEqual(passage.json()["lines"][4],
                         {"number": 5, "text": text, "highlightStart": 0, "highlightEnd": len(text)})
        self.assertEqual(self.client.get(run_url).json()["answer"], expected)
        call_url = f"/api/sessions/{self.session.pk}/transcript/citations?sequence=1"
        self.assertEqual(self.client.get(call_url).json()["bindings"][0]["snapshot"]["answer"], expected)
        self.assertEqual(self.client.get(transcript_url).json()["bindings"][0]["snapshot"]["answer"], expected)
        self.assertEqual(self.client.get(transcript_url).json()["bindings"][0]["snapshot"]["citations"][0]["citationId"], citation_id)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(any('"manifest"' in query["sql"] for query in queries))

        async def read_preview():
            return b"".join([chunk async for chunk in response.streaming_content])

        self.assertEqual(async_to_sync(read_preview)(), original.encode())
        self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
        self.grant.accessLevel = "write"
        self.grant.save()
        base = f"/api/workspaces/{self.workspace.pk}/sources/{self.source.pk}/objects"
        entry = {"id": owner.pk, "sourceVersion": owner.sourceVersion}
        trash = self.client.post(f"{base}/trash", {"objects": [entry]}, content_type="application/json")
        self.assertEqual(trash.json()["deletedIds"], [owner.pk])
        for route in (detail_url, url, f"{detail_url}/passage", citation["downloadUrl"]):
            self.assertEqual(self.client.get(route).status_code, 404)
        self.assertEqual(self.client.get(run_url).json()["citations"], [])
        self.assertTrue(SessionEvent.objects.filter(pk=final.pk).exists())
        self.assertEqual(self.tool("list_materials", {"scope": "shared"})[0]["items"], [])
        self.assertEqual(self.tool("search_materials", {"query": "引用", "scope": "shared"})[0]["hits"], [])
        with self.assertRaises(KnowledgeError):
            self.tool("read_material", result["hits"][0]["readMaterial"])
        restore = self.client.post(f"{base}/{owner.pk}/restore", {"deletionGeneration": 1},
                                   content_type="application/json")
        self.assertEqual(restore.status_code, 200, restore.content)
        self.assertEqual(self.client.get(detail_url).status_code, 200)
        self.assertEqual(self.client.get(run_url).json()["answer"], expected)
        self.assertEqual(len(self.tool("search_materials", {"query": "引用", "scope": "shared"})[0]["hits"]), 1)
        SourceObject.objects.filter(pk=owner.pk).update(sizeBytes=owner.sizeBytes + 1)
        self.assertEqual(self.client.get(url).status_code, 409)
        self.assertEqual(self.client.get(detail_url).status_code, 404)
        self.assertEqual(self.client.get(run_url).json()["citations"], [])
        SourceObject.objects.filter(pk=owner.pk).update(sizeBytes=owner.sizeBytes)
        self.assertEqual(self.client.get(detail_url).status_code, 200)
        self.grant.delete()
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(detail_url).status_code, 404)
        self.assertEqual(self.client.get(transcript_url).json()["bindings"][0]["snapshot"]["citations"], [])
        self.assertEqual(self.client.get(transcript_url).json()["bindings"][0]["snapshot"]["answer"]["references"], [])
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
        detail = self.client.get(detail_url)
        self.assertEqual(detail.status_code, 200)
        citation = detail.json()["citation"]
        self.assertEqual(citation["inputRef"], link.pk)
        self.assertEqual(citation["evidenceKind"], "workspaceSource")
        self.assertEqual(citation["originLabel"], "库")
        self.grant.delete()
        self.assertEqual(self.client.get(snapshot_url).json()["citations"], [])
        self.assertEqual(self.client.get(detail_url).status_code, 404)

    def test_revocation_refreshes_search_cursor_and_denies_saved_empty_metadata(self):
        files = [self.file(f"Shared {index}.txt") for index in range(2)]
        for owner in files:
            self.index(owner)
        self.run = self.shared_run(self.source, personal=False)
        first, _ = self.tool("search_materials", {"query": "共享", "limit": 1})
        self.assertIsNotNone(first["page"]["nextCursor"])
        empty, empty_call = self.tool("search_materials", {"query": "nothing"}, save=True)
        self.assertEqual((empty["hits"], empty["coverage"]["totalMaterials"]), ([], 2))
        listed, _ = self.tool("list_materials", {"query": "Shared", "limit": 1})
        self.assertIsNotNone(listed["nextCursor"])
        ref = listed["items"][0]["inputRef"]
        explicit_query = {"query": "nothing", "input_refs": [ref]}
        selected_empty, selected_call = self.tool("search_materials", explicit_query, save=True)
        self.assertEqual((selected_empty["hits"], selected_empty["coverage"]["totalMaterials"]), ([], 1))
        self.grant.delete()
        with self.assertRaisesRegex(KnowledgeError, "material_list_refresh_required"):
            self.tool("list_materials", {"query": "Shared", "limit": 1, "cursor": listed["nextCursor"]})
        with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
            self.tool("search_materials", {"cursor": first["page"]["nextCursor"]})
        refreshed, _ = self.tool("search_materials", {"query": "共享"})
        self.assertEqual((refreshed["hits"], refreshed["coverage"]["totalMaterials"]), ([], 0))
        for args, call in (({"query": "nothing"}, empty_call), (explicit_query, selected_call)):
            with self.subTest(args=args), self.assertRaises(KnowledgeError):
                self.tool("search_materials", args, call_id=call)

    def test_revocation_denies_the_replay_of_empty_search_through_an_attachment_ref(self):
        owner = self.file("Also attached.txt")
        self.index(owner)
        link = self.attach_source(owner)
        self.run = self.shared_run(self.source)
        args = {"query": "nothing", "input_refs": [link.pk]}
        saved, call = self.tool("search_materials", args, save=True)
        self.assertEqual((saved["hits"], saved["coverage"]["totalMaterials"]), ([], 1))
        self.assertEqual(self.tool("search_materials", args, call_id=call)[0]["coverage"], saved["coverage"])
        self.grant.delete()
        with self.assertRaisesRegex(KnowledgeError, "access_revoked"):
            self.tool("search_materials", args, call_id=call)

    @override_settings(MATERIAL_BM25_ENABLED=False)
    def test_deleted_shared_file_refreshes_cursor_and_cannot_be_relisted_or_read(self):
        for index in range(2):
            self.index(self.file(f"Shared {index}.txt"))
        file = self.file("To delete.txt")
        self.index(file)
        first, _ = self.tool("search_materials", {"query": "共享", "limit": 1})
        listed, _ = self.tool("list_materials", {"query": "To delete"})
        ref = listed["items"][0]["inputRef"]
        tombstone_stored_object(file, deleted_by=self.user)
        second, _ = self.tool("search_materials", {"cursor": first["page"]["nextCursor"]})
        self.assertNotIn(file.pk, [hit["ownerRef"] for hit in second["hits"]])
        self.assertEqual(second["coverage"]["totalMaterials"], 3)
        self.assertTrue(second["coverage"]["refreshRequired"])
        with self.assertRaises(KnowledgeError):
            self.tool("read_material", {"input_ref": ref})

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
        self.assertEqual(results["preparation"]["operations"], [])
        self.assertCountEqual([item["errorCode"] for item in results["preparation"]["failures"]],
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
            self.assertEqual(len(first["preparation"]["operations"]), 20)
            self.assertIsNotNone(first["preparation"]["nextCursor"])
            second, _ = self.tool("search_materials", {"processing_cursor": first["preparation"]["nextCursor"]})
            self.assertEqual(len(second["preparation"]["operations"]), 2)
            self.assertIsNone(second["preparation"]["nextCursor"])
        self.assertEqual(MaterialProcessingTask.objects.count(), 22)
        operation = next(item for item in second["preparation"]["operations"] if item["inputRef"].startswith("shared:"))
        args = {"operation_id": operation["operationId"]}
        self.assertEqual(self.tool("get_operation", args)[0], operation)
        self.grant.delete()
        for tool in ("get_operation", "cancel_operation"):
            with self.subTest(tool=tool), self.assertRaises(KnowledgeError):
                self.tool(tool, args)
