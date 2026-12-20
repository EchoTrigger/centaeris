from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.files.storage import default_storage
from django.test import TestCase, override_settings
from django.utils import timezone

from .material_contract import sha256_bytes
from .material_leases import claim
from .material_staging import recover_staging
from .models import (
    AgentRun, DerivedRepresentation, DerivedResource, KnowledgeSegmentTerms, MaterialProcessingTask,
    MaterialStagedObject, ModelConfig, SessionCitationProjection, SourceObject,
)
from .platform_material_commit import ProcessingOutput, commit_processing_output
from .source_index_backfill import backfill_source_indexes
from .superseded_index_gc import collect_superseded_indexes
from .test_source_word_ingestion import WordSourceFixture
from .testing import create_session


@override_settings(MATERIAL_BM25_ENABLED=True)
class SupersededIndexTests(WordSourceFixture, TestCase):
    def publish(self, spec):
        task = MaterialProcessingTask.objects.get(payload__specDigest=spec.pk)
        lease = claim(task.pk, "worker", 60, spec_digest=spec.pk)
        text, preview = b"indexed content", b"%PDF-1.4\n%%EOF"
        digest = sha256_bytes(text)
        output = ProcessingOutput(
            representation_id=task.pk, canonical_size_bytes=len(text), canonical_sha256=digest,
            preview_size_bytes=len(preview), preview_sha256=sha256_bytes(preview),
            manifest={"schema": "knowledge.derived_manifest.v1", "pageCount": 1, "pages": [{
                "pageText": {"schema": "knowledge.page_text.v1", "page": 1, "route": "nativeText",
                    "widthMillipoints": 1000, "heightMillipoints": 1000, "text": text.decode(),
                    "textSha256": digest, "spans": [{"text": text.decode(), "bbox": [0, 0, 10000, 10000]}]},
                "canonicalStartByte": 0, "canonicalEndByte": len(text),
                "canonicalStartLine": 1, "canonicalEndLine": 1,
            }]},
        )
        commit_processing_output(lease, output, BytesIO(text + preview))
        return DerivedRepresentation.objects.get(pk=task.pk)

    def setUp(self):
        super().setUp()
        self.item = SourceObject.objects.get(pk=self.upload()["objectId"])
        self.old = self.publish(self.specification)
        self.processor.specification = self.new_specification("b")
        self.processor.save()
        backfill_source_indexes(self.processor.specification)
        self.new = self.publish(self.processor.specification)
        self.now = timezone.now() + timedelta(days=31)

    def collect(self, dry_run=False):
        with patch("app_core.superseded_index_gc.timezone.now", return_value=self.now):
            return collect_superseded_indexes(dry_run)

    def test_grace_dry_run_retirement_recovery_and_rollback(self):
        self.assertEqual(collect_superseded_indexes(False), (0, 0))
        self.assertEqual(self.collect(True), (1, 0))
        self.assertEqual(DerivedResource.objects.count(), 4)
        self.assertEqual(MaterialStagedObject.objects.count(), 0)
        with patch("app_core.superseded_index_gc.timezone.now", return_value=self.now):
            call_command("gc_deleted_resources")
        self.assertEqual(self.collect(), (0, 0))
        self.assertEqual(DerivedRepresentation.objects.get(), self.new)
        self.assertEqual(KnowledgeSegmentTerms.objects.get().segment.representation_id, self.new.pk)
        self.assertEqual(DerivedResource.objects.count(), 2)
        self.assertEqual(set(MaterialStagedObject.objects.values_list("pk", flat=True)),
                         {self.old.canonicalTextKey, self.old.previewPdfKey})
        task = MaterialProcessingTask.objects.select_for_update().get(pk=self.old.pk)
        recover_staging(task, discard=True)
        self.assertEqual(self.stored_files(), {self.item.storageKey, self.new.canonicalTextKey, self.new.previewPdfKey})
        self.processor.specification = self.specification
        self.processor.save()
        backfill_source_indexes(self.specification)
        self.assertEqual(self.publish(self.specification).pk, self.old.pk)
        self.assertEqual(DerivedResource.objects.filter(state="active").count(), 4)

    def test_activity_and_citations_pin_the_exact_index(self):
        session = create_session(workspace=self.workspace, owner=self.owner)
        run = AgentRun.objects.create(workspace=self.workspace, session=session, user=self.owner,
                                      modelConfig=ModelConfig.objects.create(id="gc-model", displayName="GC"), prompt="read")
        self.assertEqual(self.collect(), (0, 0))
        AgentRun.objects.filter(pk=run.pk).update(status="completed")
        citation = SessionCitationProjection.objects.create(
            citationId="gc-citation", session=session, workspace=self.workspace, agent_run=run,
            sequence=1, ownerKind="sourceObject", ownerRef=self.item.pk, representationId=self.old.pk, locator={},
        )
        self.assertEqual(self.collect(), (0, 0))
        citation.delete()
        self.assertEqual(self.collect(), (1, 0))

    def test_trash_incomplete_terms_or_missing_replacement_bytes_keep_old_index(self):
        SourceObject.objects.filter(pk=self.item.pk).update(status="deleted", deletedAt=timezone.now())
        self.assertEqual(self.collect(), (0, 0))
        SourceObject.objects.filter(pk=self.item.pk).update(status="ready", deletedAt=None)
        default_storage.delete(self.new.previewPdfKey)
        self.assertEqual(self.collect(), (0, 1))
        self.new.segments.get().termIndexes.all().delete()
        self.assertEqual(self.collect(), (0, 0))
        self.assertTrue(default_storage.exists(self.old.previewPdfKey))
        self.assertEqual(DerivedRepresentation.objects.count(), 2)

    def test_database_failure_keeps_the_old_publication_and_files(self):
        before = self.stored_files()
        with patch.object(DerivedRepresentation, "delete", side_effect=RuntimeError("interrupted")):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                self.collect()
        self.assertEqual(self.stored_files(), before)
        self.assertEqual(DerivedResource.objects.count(), 4)
        self.assertFalse(MaterialStagedObject.objects.exists())
        self.assertEqual(self.collect(), (1, 0))

    def test_storage_error_does_not_block_another_retired_index(self):
        from .material_processor import MaterialWorker
        from . import material_staging

        self.assertEqual(self.collect(), (1, 0))
        # A second task may already have durable staging intents from a failed publication.
        task = MaterialProcessingTask.objects.get(pk=self.new.pk)
        key = f"materials/{task.pk.split(':')[-1]}/{self.new.canonicalTextSha256[7:]}/workbook.json"
        MaterialStagedObject.objects.create(storageKey=key, task=task, sizeBytes=self.new.canonicalTextSizeBytes,
                                            sha256=self.new.canonicalTextSha256)
        worker = object.__new__(MaterialWorker)
        def interrupted(task, *, discard):
            if task.pk == self.old.pk:
                raise OSError("storage offline")
            material_staging.recover_staging(task, discard=discard)
        with patch("app_core.material_processor.recover_staging", side_effect=interrupted):
            worker.recover_staged_files()
        self.assertFalse(MaterialStagedObject.objects.filter(task=task).exists())
        self.assertEqual(MaterialStagedObject.objects.filter(task_id=self.old.pk).count(), 2)
        worker.recover_staged_files()
        self.assertFalse(MaterialStagedObject.objects.exists())
        self.assertFalse(default_storage.exists(self.old.canonicalTextKey))
        self.assertTrue(default_storage.exists(self.new.canonicalTextKey))
