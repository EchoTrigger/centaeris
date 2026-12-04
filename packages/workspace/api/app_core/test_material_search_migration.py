from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event

from django.db import connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from .material_contract import sha256_bytes
from .material_search_index import mark_search_chunks_published, search_snapshot_time
from .migration_testing import isolated_migration_database
from .models import DerivedRepresentation, ProcessingSpecification


class MaterialSearchMigrationTests(TransactionTestCase):
    serialized_rollback = True
    old = [("app_core", "0070_source_object_revision")]
    new = [("app_core", "0071_material_search_chunks")]

    def test_upgrade_keeps_prior_representation_and_searchable_evidence(self):
        with isolated_migration_database(self.old) as database:
            alias = database.alias
            executor = MigrationExecutor(database)
            historical = executor.loader.project_state(self.old).apps

            def rows(apps, model):
                return apps.get_model("app_core", model).objects.using(alias)

            body = "旧索引😀"
            digest = sha256_bytes(body.encode())
            spec = rows(historical, "ProcessingSpecification").create(specDigest="sha256:" + "a" * 64, payload={})
            rep = rows(historical, "DerivedRepresentation").create(
                representationId="representation:sha256:" + "b" * 64, ownerKind="sourceObject", ownerId="source-file",
                ownerContentGeneration=3, ownerSha256=digest, processingSpecification_id=spec.pk, pageCount=1,
                canonicalTextKey="test/canonical.md", canonicalTextSizeBytes=len(body.encode()), canonicalTextSha256=digest,
                manifest={"pages": []},
            )
            locator = {"kind": "textSpan", "startByte": 0, "endByte": len(body.encode()), "pageStart": 1, "pageEnd": 1,
                       "startLine": 1, "endLine": 1}
            row = rows(historical, "KnowledgeSegment").create(segmentId="segment:sha256:" + "c" * 64, representation_id=rep.pk,
                       ordinal=0, boundedText=body, textSha256=digest, locator=locator)

            MigrationExecutor(database).migrate(self.new)
            current = MigrationExecutor(database).loader.project_state(self.new).apps
            upgraded = rows(current, "DerivedRepresentation").get(pk=rep.pk)
            legacy_segment = rows(current, "KnowledgeSegment").get(pk=row.pk)
            self.assertIsNone(upgraded.searchChunkedAt)
            self.assertIsNone(legacy_segment.canonicalSpanText)
            self.assertEqual((upgraded.ownerContentGeneration, upgraded.processingSpecification_id,
                              upgraded.canonicalTextSha256), (3, spec.pk, digest))
            self.assertEqual((legacy_segment.boundedText, legacy_segment.textSha256, legacy_segment.locator),
                             (body, digest, locator))


    def test_new_snapshot_waits_until_index_publication_is_committed(self):
        started = Event()
        marked = Event()
        release = Event()
        digest = sha256_bytes(b"material")
        spec = ProcessingSpecification.objects.create(specDigest="sha256:" + "a" * 64, payload={})
        row = DerivedRepresentation.objects.create(
            representationId="representation:sha256:" + "b" * 64, ownerKind="sourceObject", ownerId="source-file",
            ownerContentGeneration=1, ownerSha256=digest, processingSpecification=spec, pageCount=1,
            canonicalTextKey="test/canonical.md", canonicalTextSizeBytes=8, canonicalTextSha256=digest, manifest={"pages": []},
        )

        def publish():
            try:
                with transaction.atomic():
                    mark_search_chunks_published(row.pk)
                    marked.set()
                    self.assertTrue(release.wait(5))
                return DerivedRepresentation.objects.get(pk=row.pk).searchChunkedAt
            finally:
                connections.close_all()

        def snapshot():
            try:
                started.set()
                return search_snapshot_time()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            writer = executor.submit(publish)
            try:
                self.assertTrue(marked.wait(5))
                reader = executor.submit(snapshot)
                self.assertTrue(started.wait(5))
                with self.assertRaises(TimeoutError):
                    reader.result(timeout=0.25)
            finally:
                release.set()
            self.assertGreaterEqual(reader.result(timeout=5), writer.result(timeout=5))
