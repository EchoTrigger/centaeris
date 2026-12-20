from unittest.mock import patch

from django.db import connection
from django.test import Client, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext

from .models import MaterialProcessingTask, SourceObject
from .source_material_ingestion import lock_source_index_batch
from .test_source_word_ingestion import WordSourceFixture


class SourceIndexBatchTests(WordSourceFixture, TestCase):
    def retry(self, *entries, client=None, **extra):
        return (client or self.client).post(
            f"{self.base}/objects/index/retry",
            {"objects": list(entries), "processingSpecDigest": self.specification.pk, **extra},
            content_type="application/json",
        )

    def selection(self, name):
        row = self.upload(path=name)
        return {"id": row["objectId"], "sourceVersion": row["sourceVersion"]}

    @patch.dict("os.environ", {"MATERIAL_BROKER_URL": "redis://broker:6379/0"})
    @patch("app_core.material_dispatch._publish")
    def test_accepts_only_failed_and_missing_tasks_and_dispatches_after_commit(self, publish):
        failed, pending, done, missing, stale, running = [self.selection(f"{i}.docx") for i in range(6)]
        tasks = {task.payload["inputIdentity"]["ownerId"]: task for task in MaterialProcessingTask.objects.all()}
        retry = tasks[failed["id"]]
        MaterialProcessingTask.objects.filter(pk=retry.pk).update(
            status="failed", leaseEpoch=3, attemptCount=3, errorCode="material_processor_failed",
        )
        MaterialProcessingTask.objects.filter(pk=tasks[running["id"]].pk).update(status="running")
        self.publish_representation(SourceObject.objects.get(pk=done["id"]), tasks[done["id"]].pk)
        MaterialProcessingTask.objects.filter(pk=tasks[done["id"]].pk).update(status="completed")
        MaterialProcessingTask.objects.filter(pk=tasks[missing["id"]].pk).delete()
        self.upload(content=b"replacement", path="4.docx")
        unknown = {"id": "not-in-this-library", "sourceVersion": "v1"}
        entries = (stale, failed, done, pending, missing, running, unknown)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.retry(*entries)
            self.assertEqual(response.status_code, 202, response.content)
            self.assertEqual(response.json(), {
                "acceptedIds": [failed["id"], missing["id"]],
                "failedIds": [entry["id"] for entry in (stale, done, pending, running, unknown)],
            })
            publish.assert_not_called()
        self.assertCountEqual([call.args[0] for call in publish.call_args_list], [retry.pk, tasks[missing["id"]].pk])
        retry.refresh_from_db()
        self.assertEqual((retry.status, retry.leaseEpoch, retry.attemptCount, retry.errorCode), ("pending", 3, 0, ""))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.retry(*entries).json(), {"acceptedIds": [], "failedIds": [e["id"] for e in entries]})
        self.assertEqual(publish.call_count, 2)

    def test_write_csrf_and_current_specification_required(self):
        entry = self.selection("one.docx")
        MaterialProcessingTask.objects.update(status="failed")
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        self.assertEqual(self.retry(entry, client=client).status_code, 403)
        member = self.member_client("read")
        self.assertEqual(self.retry(entry, client=member).status_code, 404)
        self.grant.accessLevel = "write"
        self.grant.save()

        def revoke(*args):
            self.grant.delete()
            return lock_source_index_batch(*args)

        with patch("app_core.http.sources.lock_source_index_batch", side_effect=revoke):
            self.assertEqual(self.retry(entry, client=member).status_code, 404)
        self.processor.specification = self.new_specification("b")
        self.processor.save()
        self.assertEqual(self.retry(entry).status_code, 409)
        self.processor.delete()
        self.assertEqual(self.retry(entry).status_code, 503)
        self.assertEqual(MaterialProcessingTask.objects.get().status, "failed")

    def test_unavailable_changed_and_unsupported_files_are_not_admitted(self):
        missing, mislabeled, removed, bad_task, recovered = [self.selection(f"{i}.docx") for i in range(5)]
        MaterialProcessingTask.objects.update(status="completed")
        SourceObject.objects.filter(pk=missing["id"]).update(storageKey="not-found")
        SourceObject.objects.filter(pk=mislabeled["id"]).update(contentType="application/octet-stream")
        SourceObject.objects.filter(pk=removed["id"]).update(status="deleted")
        MaterialProcessingTask.objects.filter(payload__inputIdentity__ownerId=bad_task["id"]).update(payload={})
        result = self.retry(missing, mislabeled, recovered, removed, bad_task)
        self.assertEqual(result.json(), {
            "acceptedIds": [recovered["id"]],
            "failedIds": [e["id"] for e in (missing, mislabeled, removed, bad_task)],
        })
        self.assertEqual(MaterialProcessingTask.objects.filter(status="completed").count(), 4)

    def test_strict_selection_and_thousand_files_under_new_specification(self):
        first = self.selection("original.docx")
        original = SourceObject.objects.get(pk=first["id"])
        files = SourceObject.objects.bulk_create([
            SourceObject(workspace=self.workspace, source=self.source, objectType="file", status="ready",
                         displayPath=f"{i}.docx", displayName=f"{i}.docx", contentType=original.contentType,
                         storageKey=original.storageKey, sizeBytes=original.sizeBytes, sha256=original.sha256,
                         sourceVersion="v1") for i in range(999)
        ])
        entries = [first] + [{"id": item.pk, "sourceVersion": "v1"} for item in files]
        for invalid in ([], [first, first], [first | {"id": "\0"}], [{"id": first["id"], "source_version": "v1"}],
                        [first | {"extra": True}], entries + [{"id": "extra", "sourceVersion": "v1"}]):
            self.assertEqual(self.retry(*invalid).status_code, 400)
        self.assertEqual(self.retry(first, processing_spec_digest="bad").status_code, 400)
        self.assertEqual(self.retry(first, processingSpecDigest="bad").status_code, 400)
        self.specification = self.new_specification("b")
        self.processor.specification = self.specification
        self.processor.save()
        with CaptureQueriesContext(connection) as queries:
            result = self.retry(*entries)
        self.assertEqual(result.json(), {"acceptedIds": [entry["id"] for entry in entries], "failedIds": []})
        self.assertLess(len(queries), 100)
        self.assertEqual(MaterialProcessingTask.objects.count(), 1001)


class SourceIndexBatchSchemaTests(SimpleTestCase):
    def test_openapi(self):
        from api.urls import api

        schema = api.get_openapi_schema()
        path = "/api/workspaces/{workspace_id}/sources/{source_id}/objects/index/retry"
        self.assertTrue({202, 400, 403, 404, 409, 410, 503} <= schema["paths"][path]["post"]["responses"].keys())
        models = schema["components"]["schemas"]
        self.assertEqual(set(models["RetrySourceFilesRequest"]["required"]), {"objects", "processingSpecDigest"})
        self.assertEqual(models["RetrySourceFilesRequest"]["properties"]["objects"]["maxItems"], 1000)
        self.assertEqual(set(models["RetrySourceFilesResponse"]["required"]), {"acceptedIds", "failedIds"})
