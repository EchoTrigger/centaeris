from unittest.mock import patch

from django.test import TestCase

from .material_queue_tasks import backfill_sources
from .models import MaterialProcessingTask, SourceObject
from .source_index_backfill import backfill_source_indexes
from .test_source_word_ingestion import WordSourceFixture


class SourceIndexBackfillTests(WordSourceFixture, TestCase):
    def previous_file(self, name="report.docx"):
        row = self.upload(path=name)
        item = SourceObject.objects.get(pk=row["objectId"])
        task = MaterialProcessingTask.objects.get(payload__inputIdentity__ownerId=item.pk)
        task.status = "completed"
        task.save()
        self.publish_representation(item, task.pk)
        return item

    def upgrade(self):
        self.processor.specification = self.new_specification(image="b")
        self.processor.save()
        return self.processor.specification

    @patch.dict("os.environ", {"MATERIAL_BROKER_URL": "redis://broker:6379/0"})
    @patch("app_core.material_dispatch._publish")
    def test_upgrade_dispatches_once_after_commit_and_keeps_original_and_old_publication(self, publish):
        self.previous_file()
        original = self.stored_files()
        spec = self.upgrade()
        self.assertEqual(self.index()["objects"][0]["state"], "unindexed")
        with self.captureOnCommitCallbacks(execute=True):
            backfill_source_indexes(spec)
            backfill_source_indexes(spec)
            publish.assert_not_called()
        task = MaterialProcessingTask.objects.get(payload__specDigest=spec.pk)
        publish.assert_called_once_with(task.pk)
        self.assertEqual(self.index()["objects"][0]["state"], "pending")
        self.assertEqual(self.stored_files(), original)
        self.assertEqual(self.specification.representations.count(), 1)
        for state in ["running", "failed"]:
            task.status = state
            task.save()
            with self.captureOnCommitCallbacks(execute=True):
                backfill_source_indexes(spec)
            task.refresh_from_db()
            self.assertEqual(task.status, state)
            publish.assert_called_once()

    def test_rollback_requeues_retired_completed_task_only_when_current(self):
        item = self.previous_file()
        spec = self.upgrade()
        backfill_source_indexes(self.specification)
        self.assertEqual(MaterialProcessingTask.objects.count(), 1)
        backfill_source_indexes(spec)
        task = MaterialProcessingTask.objects.get(payload__specDigest=spec.pk)
        task.status = "completed"
        task.save()
        self.specification, old = spec, self.specification
        self.publish_representation(item, task.pk)
        old.representations.all().delete()
        backfill_source_indexes(old)
        self.assertEqual(MaterialProcessingTask.objects.filter(status="pending").count(), 0)
        self.processor.specification = old
        self.processor.save()
        backfill_source_indexes(old)
        self.assertEqual(MaterialProcessingTask.objects.get(payload__specDigest=old.pk).status, "pending")

    def test_only_previous_publications_of_current_ready_files_are_admitted(self):
        self.previous_file("older.docx")
        self.upload(path="older.docx", content=b"replaced")
        self.upload(path="never-published.docx")
        stale = self.previous_file("stale.docx")
        spec = self.upgrade()
        self.source.status = "processing"
        self.source.save()
        backfill_source_indexes(spec)
        self.source.status = "ready"
        self.source.save()
        SourceObject.objects.filter(pk=stale.pk).update(status="processing")
        backfill_source_indexes(spec)
        self.assertFalse(MaterialProcessingTask.objects.filter(payload__specDigest=spec.pk).exists())

    @patch("app_core.source_index_backfill.ADMISSION_LIMIT", 1)
    @patch("app_core.source_index_backfill.SCAN_SIZE", 2)
    @patch("app_core.material_queue_tasks.worker")
    def test_periodic_task_skips_stale_workers_and_advances_beyond_failed_and_pending(self, worker):
        items = sorted((self.previous_file(f"{i}.docx") for i in range(3)), key=lambda item: item.pk)
        spec = self.upgrade()
        current = MaterialProcessingTask.objects.filter(payload__specDigest=spec.pk)
        worker.return_value.digest = self.specification.pk
        backfill_sources.run()
        self.assertFalse(current.exists())
        worker.return_value.digest = spec.pk
        with patch.object(backfill_sources, "scan_after", "", create=True):
            backfill_sources.run()
            self.assertEqual(current.count(), 1)
            current.update(status="failed")
            backfill_sources.run()
            backfill_sources.run()
            self.assertEqual(current.filter(status="pending").count(), 2)
            self.assertEqual(current.get(status="failed").payload["inputIdentity"]["ownerId"], items[0].pk)
