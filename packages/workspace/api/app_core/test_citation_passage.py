"""Sentence citation rendering and authorization at the HTTP boundary."""

from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.core.files.storage import default_storage
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from jsonschema import Draft202012Validator

from api.ninja_api import api
from .assets import store_bytes
from .library_materials import library_descriptor
from .library_notes import save_note
from .material_block_index import BLOCK_BYTES, index_verified_text
from .material_contract import sha256_bytes
from .material_identity import representation_id
from .material_reads import bind_read_window
from .models import DerivedRepresentation, ProcessingSpecification, SessionCitationProjection, WorkspaceMembership
from .test_personal_library_materials import PersonalLibraryMaterialFixture


class CitationPassageTests(PersonalLibraryMaterialFixture, TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="citation-passage-")
        self.addCleanup(temporary.cleanup)
        storage = override_settings(MEDIA_ROOT=temporary.name)
        storage.enable()
        self.addCleanup(storage.disable)
        super().setUp()
        self.run = self.new_run()
        access = self.access(self.run)
        self.spec = ProcessingSpecification.objects.create(specDigest=access.spec_digest,
                                                           payload=access.processing_specification)
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(self.user)

    def project(self, before="上文\n😀。", quote="条件📚\n之一。", after="另一句。\n后文"):
        text = before + quote + after
        note = self.new_note("规定", text)
        canonical = store_bytes(text.encode(), "test-canonical", "canonical.md", "text/markdown")
        owner = {"ownerKind": "userLibraryObject", "ownerId": note.pk,
                 "generation": note.contentGeneration, "sha256": note.sha256}
        representation = DerivedRepresentation.objects.create(
            representationId=representation_id(owner, self.spec.pk), ownerKind=owner["ownerKind"], ownerId=note.pk,
            ownerContentGeneration=note.contentGeneration, ownerSha256=note.sha256, processingSpecification=self.spec,
            pageCount=1, canonicalTextKey=canonical["storageKey"], canonicalTextSizeBytes=canonical["sizeBytes"],
            canonicalTextSha256=canonical["sha256"], manifest={"pages": [{
                "canonicalStartByte": 0, "canonicalEndByte": len(text.encode()),
                "canonicalStartLine": 1, "canonicalEndLine": 1 + text.count("\n"),
                "pageText": {"page": 1, "route": "nativeText"},
            }]})
        index_verified_text(representation, text.encode())
        citation = SessionCitationProjection.objects.create(
            citationId="citation:" + uuid4().hex, workspace=self.workspace, session=self.session, agent_run=self.run,
            sequence=2, inputRef=library_descriptor(self.run, note)["inputRef"], ownerRef=note.pk,
            ownerKind=owner["ownerKind"], displayName=note.displayName, evidenceKind="personalLibrary",
            ownerSha256=note.sha256, ownerGeneration=note.contentGeneration, representationId=representation.pk,
            specDigest=self.spec.pk, sourceToolCallId="read", evidenceSha256=sha256_bytes(quote.encode()),
            locator={"kind": "textSpan", "precision": "sentence",
                     "startByte": len(before.encode()), "endByte": len((before + quote).encode()),
                     "startLine": before.count("\n") + 1, "endLine": (before + quote).count("\n") + 1,
                     "pageStart": 1, "pageEnd": 1})
        self.url = f"/api/citations/{citation.pk}/passage"
        return note, citation, representation

    def test_only_the_selected_sentence_is_marked_with_browser_offsets(self):
        _, citation, _ = self.project()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(response.json(), {"citationId": citation.pk, "lines": [
            {"number": 1, "text": "上文", "highlightStart": None, "highlightEnd": None},
            {"number": 2, "text": "😀。条件📚", "highlightStart": 3, "highlightEnd": 7},
            {"number": 3, "text": "之一。另一句。", "highlightStart": 0, "highlightEnd": 3},
            {"number": 4, "text": "后文", "highlightStart": None, "highlightEnd": None},
        ]})
        detail = self.client.get(f"/api/citations/{citation.pk}")
        self.assertEqual(detail.status_code, 200)
        self.assertNotIn("precision", detail.json()["citation"]["locator"])
        invalid = self.client.get(self.url, {"startByte": 0})
        self.assertEqual(invalid.status_code, 400)
        self.client.logout()
        denied = self.client.get(self.url)
        self.assertEqual(denied.status_code, 401)
        schema = api.get_openapi_schema()
        method = schema["paths"]["/api/citations/{citation_id}/passage"]["get"]
        responses = {str(code): entry for code, entry in method["responses"].items()}
        for result in (response, invalid, denied):
            body = responses[str(result.status_code)]["content"]["application/json"]["schema"]
            Draft202012Validator({**body, "components": schema["components"]}).validate(result.json())

    def test_context_is_bounded_by_lines_and_bytes_even_on_unbroken_text(self):
        self.project(before="前文\n" * 180, quote="条件。", after="\n后文" * 190)
        lines = self.client.get(self.url).json()["lines"]
        self.assertEqual((lines[0]["number"], lines[-1]["number"]), (169, 193))
        self.project(before="甲" * 12000, quote="条件。", after="乙" * 12000)
        line, = self.client.get(self.url).json()["lines"]
        self.assertLess(len(line["text"].encode()), 17000)
        self.assertEqual(line["text"][line["highlightStart"]:line["highlightEnd"]], "条件。")

    def test_cross_block_citation_checks_only_two_complete_blocks_and_keeps_global_offsets(self):
        before = "a\n" * (BLOCK_BYTES - 1)
        quote = "📚一行。\n第二行。"
        _, citation, rep = self.project(before=before, quote=quote, after="x" * (BLOCK_BYTES * 2))
        actual_open = default_storage.open
        reads = []

        def track(key, mode):
            source = actual_open(key, mode)
            if key == rep.canonicalTextKey:
                read = source.read

                def counted(*args):
                    position = source.tell()
                    content = read(*args)
                    reads.append((position, len(content)))
                    return content

                source.file.read = counted
            return source

        with patch.object(default_storage, "open", side_effect=track):
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(reads, [(BLOCK_BYTES, BLOCK_BYTES), (2 * BLOCK_BYTES, BLOCK_BYTES)])
        lines = [line for line in response.json()["lines"] if line["highlightStart"] is not None]
        self.assertEqual([line["number"] for line in lines], [BLOCK_BYTES, BLOCK_BYTES + 1])
        self.assertEqual([line["highlightEnd"] for line in lines], [5, 4])
        self.assertEqual(lines[0]["number"], citation.locator["startLine"])

    def test_corrupt_context_and_missing_block_cannot_fall_back_to_an_unverified_read(self):
        _, _, rep = self.project(before="x" * BLOCK_BYTES, quote="test.", after="y" * BLOCK_BYTES)
        with default_storage.open(rep.canonicalTextKey, "r+b") as source:
            source.seek(BLOCK_BYTES - 1)
            source.write(b"z")
        self.assertEqual(self.client.get(self.url).status_code, 404)
        rep.canonicalBlocks.filter(ordinal=0).delete()
        with patch.object(default_storage, "open", side_effect=AssertionError("unexpected body read")):
            self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_material_read_checks_note_identity_without_fetching_verified_original(self):
        _, citation, rep = self.project()
        binding = {"inputRef": citation.inputRef, "representationId": rep.pk}
        with CaptureQueriesContext(connection) as queries:
            bound, current = bind_read_window(self.access(self.run), binding)
        self.assertEqual(current.pk, rep.pk)
        self.assertEqual(bound.input_identity["sha256"], citation.ownerSha256)
        self.assertIsNone(bound.content_source)
        for column in ('."markdown"', '"manifest"'):
            self.assertFalse(any(column in q["sql"] for q in queries), column)

    def test_passage_does_not_fetch_the_note_body_or_document_manifest(self):
        self.project(before="x" * (BLOCK_BYTES * 3) + "\n")
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        selected = [q["sql"].partition(" FROM ")[0] for q in queries]
        for column in ('."markdown"', '."manifest"'):
            self.assertFalse(any(column in statement for statement in selected), column)

    def test_missing_or_inconsistent_evidence_cannot_show_text(self):
        _, citation, representation = self.project()
        projection = SessionCitationProjection.objects.filter(pk=citation.pk)
        old = citation.locator.copy()
        old.pop("precision")
        projection.update(locator=old)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        for changes in ({"startByte": 2}, {"startLine": 1}, {"endLine": True}):
            projection.update(locator={**citation.locator, **changes})
            self.assertEqual(self.client.get(self.url).status_code, 409)
        projection.update(locator=citation.locator, evidenceSha256=sha256_bytes(b"other"))
        self.assertEqual(self.client.get(self.url).status_code, 409)
        projection.update(evidenceSha256=citation.evidenceSha256)
        DerivedRepresentation.objects.filter(pk=representation.pk).update(canonicalTextSha256=sha256_bytes(b"wrong"))
        self.assertEqual(self.client.get(self.url).json(), {"error": "citation_representation_not_available"})

    def test_passage_respects_owner_membership_and_captured_note_generation(self):
        note, _, _ = self.project()
        WorkspaceMembership.objects.create(workspace=self.workspace, user=self.other, role="member")
        self.client.force_login(self.other)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.client.force_login(self.user)
        save_note(self.user, note.pk, save_id=uuid4().hex, base_generation=note.contentGeneration,
                  display_name=note.displayName, markdown="新版本")
        stale = self.client.get(self.url)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json(), {"error": "citation_source_stale"})
        WorkspaceMembership.objects.filter(workspace=self.workspace, user=self.user).delete()
        self.assertEqual(self.client.get(self.url).status_code, 404)
