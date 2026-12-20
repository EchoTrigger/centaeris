from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from threading import Barrier
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connections
from django.db.migrations.executor import MigrationExecutor
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from . import test_platform_material_commit as commits
from .material_contract import sha256_bytes
from .material_query_terms import iter_terms, query_terms
from .material_search_index import rebuild_legacy_representation
from .material_term_index import INDEX_VERSION, backfill_representation
from .migration_testing import isolated_migration_database
from .models import DerivedRepresentation, KnowledgeSegment, KnowledgeSegmentTerms, ProcessingSpecification


class MaterialTermStreamTests(SimpleTestCase):
    def test_document_occurrences_survive_query_filtering(self):
        folded = "检索 检索 鹿 42 ABC-123 abc-123".casefold()
        self.assertEqual(list(iter_terms(folded)), ["检索", "检索", "鹿", "42", "abc", "123", "abc", "123"])
        self.assertEqual(query_terms(folded), ["检索", "abc", "123"])
        self.assertEqual(list(iter_terms("!?")), [])
        self.assertEqual(query_terms("!?"), ["!?"])


class MaterialTermIndexTests(TestCase):
    setUp = commits.PlatformMaterialCommitTests.setUp
    publish = commits.PlatformMaterialCommitTests.publish

    def backfill(self):
        output = StringIO()
        call_command("backfill_material_terms", representation_ids=[self.rep], stdout=output, stderr=StringIO())
        return output.getvalue()

    @override_settings(MATERIAL_BM25_ENABLED=False)
    def test_initialization_skips_disabled_index_then_rebuilds_legacy_and_missing_terms(self):
        self.publish()
        legacy = published_segment(ProcessingSpecification, DerivedRepresentation, KnowledgeSegment)
        DerivedRepresentation.objects.filter(pk=self.rep).update(searchChunkedAt=None)
        call_command("initialize_material_search", stdout=StringIO())
        self.assertFalse(KnowledgeSegmentTerms.objects.exists())
        self.assertIsNone(DerivedRepresentation.objects.get(pk=self.rep).searchChunkedAt)

        with override_settings(MATERIAL_BM25_ENABLED=True):
            call_command("initialize_material_search", stdout=StringIO())
            self.assertIsNotNone(DerivedRepresentation.objects.get(pk=self.rep).searchChunkedAt)
            self.assertEqual(KnowledgeSegmentTerms.objects.get(segment=legacy).frequencies["abc"], 2)
            rows = set(KnowledgeSegmentTerms.objects.filter(version=INDEX_VERSION).values_list("pk", flat=True))
            self.assertEqual(len(rows), 2)
            call_command("initialize_material_search", stdout=StringIO())
            self.assertSetEqual(set(KnowledgeSegmentTerms.objects.values_list("pk", flat=True)), rows)

    @override_settings(MATERIAL_BM25_ENABLED=True)
    def test_initialization_stops_on_changed_material(self):
        self.publish()
        KnowledgeSegment.objects.update(boundedText="changed")
        with self.assertRaisesRegex(CommandError, "material_segment_digest_mismatch"):
            call_command("initialize_material_search", stdout=StringIO(), stderr=StringIO())

    @override_settings(MATERIAL_BM25_ENABLED=True)
    def test_commit_replay_and_cascade(self):
        self.publish()
        self.publish()
        segment = KnowledgeSegment.objects.get()
        terms = KnowledgeSegmentTerms.objects.get()
        self.assertEqual((terms.segment_id, terms.version, terms.textSha256),
                         (segment.pk, INDEX_VERSION, sha256_bytes(self.output)))
        self.assertEqual(terms.frequencies, {"processed": 1, "evidence": 1})
        self.assertEqual(terms.length, 2)
        self.assertIn("segments=0 failed=0 remaining=0", self.backfill())
        DerivedRepresentation.objects.get().delete()
        self.assertFalse(KnowledgeSegmentTerms.objects.exists())

    @override_settings(MATERIAL_BM25_ENABLED=True)
    def test_term_insert_failure_does_not_publish_chunks(self):
        with patch.object(KnowledgeSegmentTerms.objects, "bulk_create", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.publish()
        commits.PlatformMaterialCommitTests.assert_no_publication(self)
        self.assertFalse(KnowledgeSegmentTerms.objects.exists())

    @override_settings(MATERIAL_BM25_ENABLED=False)
    def test_backfill_does_not_replace_old_versions_or_change_publication(self):
        self.publish()
        segment = KnowledgeSegment.objects.get()
        timestamp = segment.representation.searchChunkedAt
        self.assertFalse(KnowledgeSegmentTerms.objects.exists())
        old = KnowledgeSegmentTerms.objects.create(
            segment=segment, version="old", textSha256=segment.textSha256, length=1, frequencies={"old": 1},
        )
        self.assertIn("segments=1 failed=0 remaining=0", self.backfill())
        self.assertIn("segments=0 failed=0 remaining=0", self.backfill())
        self.assertEqual(KnowledgeSegmentTerms.objects.get(version=INDEX_VERSION).length, 2)
        old.refresh_from_db()
        self.assertEqual(old.frequencies, {"old": 1})
        self.assertEqual(DerivedRepresentation.objects.get().searchChunkedAt, timestamp)

    @override_settings(MATERIAL_BM25_ENABLED=False)
    def test_backfill_rejects_modified_bytes_and_rolls_back_the_whole_representation(self):
        self.publish()
        first = KnowledgeSegment.objects.get()
        KnowledgeSegment.objects.bulk_create([
            KnowledgeSegment(segmentId=f"segment:{ordinal:03d}", representation_id=self.rep, ordinal=ordinal,
                             boundedText="ok", textSha256=sha256_bytes(b"ok"), locator={})
            for ordinal in range(1, 251)
        ])
        KnowledgeSegment.objects.filter(pk=first.pk).update(boundedText="changed")
        with self.assertRaises(CommandError):
            self.backfill()
        self.assertFalse(KnowledgeSegmentTerms.objects.exists())
        KnowledgeSegment.objects.filter(pk=first.pk).update(boundedText=first.boundedText)
        self.assertIn("segments=251 failed=0 remaining=0", self.backfill())

    @override_settings(MATERIAL_BM25_ENABLED=True)
    def test_existing_version_requires_matching_index_digest_and_original_bytes(self):
        self.publish()
        terms = KnowledgeSegmentTerms.objects.get()
        KnowledgeSegmentTerms.objects.update(textSha256=sha256_bytes(b"changed"))
        with self.assertRaisesRegex(CommandError, "material_segment_digest_mismatch"):
            self.backfill()
        KnowledgeSegmentTerms.objects.update(textSha256=terms.textSha256)
        KnowledgeSegment.objects.update(boundedText="changed")
        with self.assertRaisesRegex(CommandError, "material_segment_digest_mismatch"):
            self.backfill()

    @override_settings(MATERIAL_BM25_ENABLED=True)
    def test_unrelated_legacy_rows_do_not_block_targeted_backfill(self):
        self.publish()
        other = published_segment(ProcessingSpecification, DerivedRepresentation, KnowledgeSegment)
        DerivedRepresentation.objects.filter(pk=other.representation_id).update(searchChunkedAt=None)
        self.assertIn("segments=0 failed=0 remaining=0", self.backfill())
        with self.assertRaisesRegex(CommandError, "reindex_material_search first"):
            call_command("backfill_material_terms", stdout=StringIO())

    @override_settings(MATERIAL_BM25_ENABLED=True)
    def test_legacy_rebuild_replaces_all_generations_and_publishes_terms(self):
        self.publish()
        DerivedRepresentation.objects.filter(pk=self.rep).update(searchChunkedAt=None)
        KnowledgeSegmentTerms.objects.update(version="old")
        with self.assertRaisesRegex(CommandError, "reindex_material_search first"):
            self.backfill()
        self.assertTrue(rebuild_legacy_representation(self.rep))
        self.assertIn("segments=0 failed=0 remaining=0", self.backfill())
        self.assertIsNotNone(DerivedRepresentation.objects.get().searchChunkedAt)
        self.assertEqual(KnowledgeSegmentTerms.objects.get().version, INDEX_VERSION)


def published_segment(spec_model, rep_model, segment_model):
    text = "旧资料 资料 ABC ABC"
    digest = sha256_bytes(text.encode())
    spec = spec_model.objects.create(specDigest="sha256:" + "a" * 64, payload={})
    rep = rep_model.objects.create(
        representationId="representation:sha256:" + "b" * 64, ownerKind="sourceObject", ownerId="source",
        ownerContentGeneration=1, ownerSha256=digest, processingSpecification_id=spec.pk, pageCount=1,
        canonicalTextKey="test/canonical.md", canonicalTextSizeBytes=len(text.encode()), canonicalTextSha256=digest,
        manifest={"pages": []}, searchChunkedAt=timezone.now(),
    )
    return segment_model.objects.create(
        segmentId="segment:sha256:" + "c" * 64, representation_id=rep.pk, ordinal=0,
        boundedText=text, textSha256=digest, locator={"startByte": 0, "endByte": len(text.encode())},
    )


class MaterialTermIndexMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_upgrade_preserves_historical_segment_until_explicit_backfill(self):
        previous = [("app_core", "0077_workspace_directory_encoding")]
        target = [("app_core", "0078_knowledge_segment_terms")]
        with isolated_migration_database(previous) as database:
            old = MigrationExecutor(database).loader.project_state(previous).apps
            segment = published_segment(*(old.get_model("app_core", name) for name in (
                "ProcessingSpecification", "DerivedRepresentation", "KnowledgeSegment",
            )))
            MigrationExecutor(database).migrate(target)
            migrated = MigrationExecutor(database).loader.project_state(target).apps
            upgraded = migrated.get_model("app_core", "KnowledgeSegment").objects.using(database.alias).get(pk=segment.pk)
            self.assertEqual((upgraded.boundedText, upgraded.textSha256, upgraded.locator),
                             (segment.boundedText, segment.textSha256, segment.locator))
            self.assertFalse(KnowledgeSegmentTerms.objects.using(database.alias).exists())
            MigrationExecutor(database).migrate([("app_core", "0082_segment_source_context")])
            current = KnowledgeSegment.objects.using(database.alias).get(pk=segment.pk)
            self.assertEqual(current.contextSpans, [])
            self.assertEqual((current.boundedText, current.textSha256, current.locator),
                             (segment.boundedText, segment.textSha256, segment.locator))

    def test_concurrent_backfill_creates_one_complete_row(self):
        segment = published_segment(ProcessingSpecification, DerivedRepresentation, KnowledgeSegment)
        start = Barrier(2)

        def worker():
            try:
                start.wait(timeout=10)
                return backfill_representation(segment.representation_id)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            jobs = [executor.submit(worker) for _ in range(2)]
            self.assertCountEqual([job.result(timeout=15) for job in jobs], [0, 1])
        terms = KnowledgeSegmentTerms.objects.get()
        self.assertEqual(terms.frequencies["abc"], 2)
        self.assertEqual(terms.length, sum(terms.frequencies.values()))
