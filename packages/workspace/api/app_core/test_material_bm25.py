"""Exercise BM25 through the native Workspace material tools and receipt store."""

from io import StringIO

from django.core.management import call_command
from django.test import TestCase, override_settings

from . import test_shared_material_retrieval as shared
from .assets import tombstone_stored_object
from .material_contract import KnowledgeError, sha256_bytes
from .models import DerivedRepresentation, KnowledgeSegmentTerms, MaterialEvidenceReceipt, SourceObject


@override_settings(MATERIAL_BM25_ENABLED=True)
class MaterialBM25Tests(TestCase):
    def setUp(self):
        self.materials = shared.SharedMaterialRetrievalTests()
        self.materials.setUp()
        self.materials.run = self.materials.shared_run(self.materials.source, personal=False)

    def add_file(self, name, text, source=None):
        owner = self.materials.file(name, text, source=source)
        self.materials.index(owner, text)
        return owner

    def search(self, **kwargs):
        return self.materials.tool("search_materials", kwargs)[0]

    def rankings(self, **kwargs):
        return [(hit["ownerRef"], hit["score"]) for hit in self.search(**kwargs)["hits"]]

    def test_combined_scope_includes_only_authorized_indexed_owners(self):
        materials = self.materials
        materials.run = materials.shared_run(materials.source, personal=True)
        shared_owner = self.add_file("shared.txt", "ledger")
        note = materials.new_note("My note", "ledger")
        other = materials.new_note("Another user", "ledger", owner=materials.other)
        for owner in (note, other):
            materials.index(owner, "ledger")
        materials.new_note("Unindexed", "ledger")
        combined = self.search(query="ledger")
        self.assertCountEqual([hit["ownerRef"] for hit in combined["hits"]], [note.pk, shared_owner.pk])
        library = self.search(query="ledger", scope="library")
        self.assertEqual([hit["ownerRef"] for hit in library["hits"]], [note.pk])
        materials.grant.delete()
        self.assertEqual([hit["ownerRef"] for hit in self.search(query="ledger")["hits"]], [note.pk])

    def test_rare_term_outside_lexical_window_and_recent_order(self):
        rare = self.add_file("rare.txt", "quartz")
        for number in range(18):
            newest = self.add_file(f"archive-{number}.txt", "ledger " * 8)
        args = {"query": "ledger quartz", "limit": 1}
        result = self.search(**args)
        self.assertEqual([hit["ownerRef"] for hit in result["hits"]], [rare.pk])
        self.assertEqual(self.search(**args, ranking="recent")["hits"][0]["ownerRef"], newest.pk)

    def test_unselected_and_replaced_text_do_not_change_scores(self):
        one = self.add_file("one.txt", "quartz ledger")
        two = self.add_file("two.txt", "ledger")
        args = {"query": "ledger quartz", "scope": "shared"}
        before = self.rankings(**args)
        self.assertEqual([owner for owner, _ in before], [one.pk, two.pk])
        outside = self.materials.new_source("Granted but unselected")
        self.materials.grant_source(outside)
        self.add_file("other.txt", "quartz " * 90, source=outside)
        self.assertEqual(self.rankings(**args), before)

        self.materials.update_file(one, "quartz ledger")
        current = DerivedRepresentation.objects.get(
            ownerId=one.pk, ownerKind="sourceObject", ownerContentGeneration=one.contentGeneration,
        )
        self.assertEqual(self.rankings(**args), before)
        self.assertEqual(self.search(**args)["hits"][0]["representationId"], current.pk)

    def test_tied_pagination_and_removed_nonmatch_invalidate_statistics(self):
        owners = [self.add_file(f"{i}.txt", "ledger") for i in range(5)]
        SourceObject.objects.filter(pk__in=[owner.pk for owner in owners]).update(updatedAt=owners[0].updatedAt)
        unrelated = self.add_file("other.txt", "calibration history")
        first = self.search(query="ledger", limit=2)
        cursor = first["page"]["nextCursor"]
        self.assertIsNotNone(cursor)
        second = self.search(cursor=cursor)
        last = self.search(cursor=second["page"]["nextCursor"])
        self.assertIsNone(last["page"]["nextCursor"])
        hits = first["hits"] + second["hits"] + last["hits"]
        self.assertCountEqual([hit["ownerRef"] for hit in hits], [owner.pk for owner in owners])
        self.assertEqual([hit["segmentId"] for hit in hits], sorted(hit["segmentId"] for hit in hits))
        self.assertEqual(len({hit["score"] for hit in hits}), 1)

        tombstone_stored_object(unrelated, deleted_by=self.materials.user)
        with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
            self.search(cursor=cursor)
        refreshed = self.search(query="ledger")
        self.assertEqual(len(refreshed["hits"]), 5)
        self.assertNotEqual(refreshed["hits"][0]["score"], hits[0]["score"])

    def test_attachment_alias_is_counted_once_and_only_delivered_evidence_has_a_receipt(self):
        text = "青藤项目 ledger 档案"
        owner = self.add_file("shared.txt", text)
        self.add_file("other.txt", "ledger")
        args = {"query": "青藤项目 ledger"}
        before = self.rankings(**args)
        link = self.materials.attach_source(owner)
        self.materials.run = self.materials.shared_run(self.materials.source, personal=False)
        self.assertEqual(self.rankings(**args), before)
        args["limit"] = 1
        page, call = self.materials.tool("search_materials", args, save=True)
        hit, = page["hits"]
        self.assertEqual(hit["inputRef"], link.pk)
        self.assertEqual(hit["content"], text)
        self.assertEqual(hit["evidenceSha256"], sha256_bytes(text.encode()))
        self.assertEqual(hit["locator"]["endByte"], len(text.encode()))
        self.assertEqual(len(page["citationIds"]), 1)
        evidence, = MaterialEvidenceReceipt.objects.get(pk=page["receiptId"]).evidence
        self.assertEqual(evidence["evidenceSha256"], hit["evidenceSha256"])
        self.assertEqual(evidence["locator"], hit["locator"])
        read, _ = self.materials.tool("read_material", hit["readMaterial"])
        self.assertEqual(read["items"][0]["content"], text)

        self.materials.grant.delete()
        with self.assertRaises(KnowledgeError):
            self.materials.tool("search_materials", args, call_id=call)
        with self.assertRaises(KnowledgeError):
            self.materials.tool("read_material", hit["readMaterial"])
        with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
            self.search(cursor=page["page"]["nextCursor"])

    def test_missing_terms_for_nonmatching_segment_prevent_partial_scoring(self):
        self.add_file("matched.txt", "ledger")
        missing = self.add_file("missing.txt", "unrelated")
        KnowledgeSegmentTerms.objects.filter(segment__representation__ownerId=missing.pk).delete()
        with self.assertRaisesRegex(KnowledgeError, "material_search_index_unavailable"):
            self.search(query="ledger")
        self.assertEqual(self.search(query="ledger", ranking="recent")["hits"][0]["content"], "ledger")

    def test_reenable_after_publication_with_ranking_disabled(self):
        text = "青藤项目 ledger"
        before = self.add_file("before.txt", text)
        with override_settings(MATERIAL_BM25_ENABLED=False):
            during = self.add_file("during.txt", text)
            self.assertCountEqual(
                [hit["ownerRef"] for hit in self.search(query="ledger")["hits"]], [before.pk, during.pk],
            )
            self.assertFalse(KnowledgeSegmentTerms.objects.filter(segment__representation__ownerId=during.pk).exists())
        call_command("initialize_material_search", stdout=StringIO())
        after = self.add_file("after.txt", text)
        hits = self.search(query="青藤项目 ledger")["hits"]
        self.assertCountEqual([hit["ownerRef"] for hit in hits], [before.pk, during.pk, after.pk])
        self.assertEqual(len({hit["score"] for hit in hits}), 1)
        self.assertEqual(KnowledgeSegmentTerms.objects.count(), 3)

    def test_bm25_term_counts_length_and_whole_phrase_bonus(self):
        from math import log

        self.add_file("short.txt", "ledger")
        self.add_file("repeat.txt", "ledger ledger")
        self.add_file("other.txt", "unrelated words here")
        hits = self.search(query="ledger")["hits"]
        self.assertEqual([hit["content"] for hit in hits], ["ledger ledger", "ledger"])
        # Three segments, two contain ledger, the average length is two.
        for hit, tf in zip(hits, [2, 1], strict=True):
            expected = 2 + log(4 / 2.5) * (2.2 * tf) / (tf + 1.2 * (0.25 + 0.75 * tf / 2))
            self.assertEqual(hit["score"], round(expected * 1_000_000_000))

    def test_literal_wildcards_and_chinese_word_boundaries(self):
        self.add_file("symbols.txt", "青藤项目 20%")
        self.add_file("other.txt", "青草 藤条 200")
        self.assertEqual([hit["content"] for hit in self.search(query="%")["hits"]], ["青藤项目 20%"])
        self.assertEqual([hit["content"] for hit in self.search(query="青藤")["hits"]], ["青藤项目 20%"])

    def test_search_cursor_rejects_a_ranking_change(self):
        for i in range(2):
            self.add_file(f"{i}.txt", "ledger")
        args = {"query": "ledger", "limit": 1}
        cursor = self.search(**args)["page"]["nextCursor"]
        with override_settings(MATERIAL_BM25_ENABLED=False):
            with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
                self.search(cursor=cursor)
            lexical = self.search(**args)["page"]["nextCursor"]
        with self.assertRaisesRegex(KnowledgeError, "material_search_refresh_required"):
            self.search(cursor=lexical)
