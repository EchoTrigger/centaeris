from datetime import timedelta
from unittest.mock import patch

from asgiref.sync import async_to_sync
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, SimpleTestCase, TestCase
from django.utils import timezone

from .models import MaterialProcessingTask, Source, SourceObject
from .source_material_ingestion import verify_source_original
from .test_source_word_ingestion import WordSourceFixture


class SourceFileTrashTests(WordSourceFixture, TestCase):
    def selection(self, **kwargs):
        row = self.upload(**kwargs)
        return {"id": row["objectId"], "sourceVersion": row["sourceVersion"]}

    def trash(self, *entries, client=None):
        return (client or self.client).post(
            f"{self.base}/objects/trash", {"objects": list(entries)}, content_type="application/json")

    def restore(self, entry, generation=1, client=None):
        return (client or self.client).post(
            f"{self.base}/objects/{entry['id']}/restore", {"deletionGeneration": generation},
            content_type="application/json")

    def test_partial_success_only_trashes_exact_current_files_in_selected_source(self):
        stale = self.selection()
        current = self.selection(content=b"replacement")
        selected = self.selection(path="Other.docx")
        other = Source.objects.create(workspace=self.workspace, name="Other", sourceType="fileTree",
                                      createdBy=self.owner, status="ready")
        foreign = SourceObject.objects.create(workspace=self.workspace, source=other, status="ready",
                                              objectType="file", displayPath="Other.docx", sourceVersion="v1")
        result = self.trash(stale, selected, {"id": foreign.pk, "sourceVersion": "v1"})
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json(), {"deletedIds": [selected["id"]], "failedIds": [current["id"], foreign.pk]})
        self.assertEqual(self.index()["objects"][0]["sourceVersion"], current["sourceVersion"])
        self.assertEqual([item["id"] for item in self.client.get(f"{self.base}/objects").json()["objects"]],
                         [current["id"]])
        foreign.refresh_from_db()
        self.assertEqual(foreign.status, "ready")
        self.assertEqual(self.trash(selected).json()["failedIds"], [selected["id"]])
        self.assertEqual(self.restore(selected).status_code, 200)
        self.assertEqual(len(self.index()["objects"]), 2)

    def test_access_csrf_and_generation_are_rechecked(self):
        entry = self.selection()
        protected = Client(enforce_csrf_checks=True)
        protected.force_login(self.owner)
        self.assertEqual(self.trash(entry, client=protected).json(), {"error": "csrf_failed"})
        member = self.member_client("read")
        self.assertEqual(self.trash(entry, client=member).status_code, 404)
        self.grant.accessLevel = "write"
        self.grant.save()
        self.assertEqual(member.delete(self.base).status_code, 404)
        self.assertEqual(self.trash(entry, client=member).json()["deletedIds"], [entry["id"]])
        self.assertEqual(self.restore(entry, client=protected).json(), {"error": "csrf_failed"})
        self.assertEqual(self.restore(entry, client=member).status_code, 200)
        self.trash(entry)
        self.assertEqual(self.restore(entry, 1).status_code, 409)

        def revoke(item):
            verify_source_original(item)
            self.grant.delete()

        with patch("app_core.http.sources.verify_source_original", side_effect=revoke):
            self.assertEqual(self.restore(entry, 2, client=member).status_code, 404)
        self.assertEqual(self.index()["objects"], [])
        self.assertEqual(self.restore(entry, 2).status_code, 200)

    def test_reupload_uses_new_owner_and_conflict_preserves_both_originals(self):
        first = self.selection()
        self.trash(first)
        second = self.selection(content=b"new")
        self.assertNotEqual(first["id"], second["id"])
        result = self.restore(first)
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json()["error"], "source_import_path_conflict")
        self.assertEqual(self.index()["objects"][0]["objectId"], second["id"])
        self.trash(second)
        self.assertEqual(self.restore(first).status_code, 200)
        self.assertEqual(self.index()["objects"][0]["objectId"], first["id"])
        self.assertEqual(len(self.stored_files()), 2)

    def test_direct_upload_download_and_restore_from_trash_listing_without_processor(self):
        self.processor.delete()

        def upload():
            return self.client.post(f"{self.base}/objects", {"file": SimpleUploadedFile("old.txt", b"original")})

        original = upload()
        self.assertEqual(original.status_code, 201, original.content)
        item = original.json()["object"]
        self.assertEqual(upload().status_code, 409)
        self.assertEqual(len(self.stored_files()), 1)
        entry = {"id": item["id"], "sourceVersion": item["sourceVersion"]}
        download = f"/api/source-objects/{item['id']}/download"
        self.assertEqual(self.trash(entry).json()["deletedIds"], [item["id"]])
        self.assertEqual(self.client.get(download).status_code, 404)
        trash = f"/api/workspaces/{self.workspace.pk}/trash"
        row, = self.client.get(trash).json()["items"]
        self.assertEqual((row["kind"], row["sourceId"], row["id"]), ("sourceObject", self.source.pk, item["id"]))
        self.assertEqual(self.restore(row, row["deletionGeneration"]).json(), {"ok": True})
        self.assertEqual(self.client.get(trash).json()["items"], [])
        response = self.client.get(download)
        self.assertEqual(response.status_code, 200)

        async def read_download():
            return b"".join([chunk async for chunk in response.streaming_content])

        self.assertEqual(async_to_sync(read_download)(), b"original")
        self.assertFalse(MaterialProcessingTask.objects.exists())

    def test_restore_rejects_unavailable_corrupted_or_expired_files(self):
        entry = self.selection()
        self.trash(entry)
        item = SourceObject.objects.get(pk=entry["id"])
        path = self.storage_root / item.storageKey
        original = path.read_bytes()
        path.write_bytes(b"x" * len(original))
        self.assertEqual(self.restore(entry).json()["error"], "material_source_integrity_mismatch")
        path.unlink()
        self.assertEqual(self.restore(entry).json()["error"], "material_source_unavailable")
        path.write_bytes(original)
        self.assertEqual(self.client.delete(self.base).status_code, 200)
        self.assertEqual(self.restore(entry).status_code, 410)
        self.assertEqual(self.client.post(f"{self.base}/restore").status_code, 200)
        self.assertEqual(self.index()["objects"], [])
        SourceObject.objects.filter(pk=item.pk).update(deletedAt=timezone.now() - timedelta(days=30))
        self.assertEqual(self.restore(entry).status_code, 410)
        self.assertEqual(self.index()["objects"], [])

    def test_restore_requeues_failed_and_new_specification_but_reuses_current_index(self):
        entry = self.selection()
        task = MaterialProcessingTask.objects.get()
        self.trash(entry)
        MaterialProcessingTask.objects.update(status="failed", attemptCount=3, errorCode="material_source_unavailable")
        self.assertEqual(self.restore(entry).status_code, 200)
        task.refresh_from_db()
        self.assertEqual((task.status, task.attemptCount, task.errorCode), ("pending", 0, ""))
        self.publish_representation(SourceObject.objects.get(pk=entry["id"]), task.pk)
        MaterialProcessingTask.objects.update(status="completed")
        self.trash(entry)
        self.assertEqual(self.restore(entry, 2).status_code, 200)
        self.assertEqual(self.index()["objects"][0]["state"], "indexed")
        self.assertEqual(MaterialProcessingTask.objects.get().status, "completed")
        self.trash(entry)
        self.processor.specification = self.new_specification("b")
        self.processor.save()
        self.assertEqual(self.restore(entry, 3).status_code, 200)
        self.assertEqual(self.index()["objects"][0]["state"], "pending")
        self.assertEqual(MaterialProcessingTask.objects.count(), 2)

    def test_strict_payload_and_thousand_file_batch(self):
        files = SourceObject.objects.bulk_create([
            SourceObject(workspace=self.workspace, source=self.source, status="ready", objectType="file",
                         displayPath=f"{i}.md", sourceVersion="v1") for i in range(1000)
        ])
        entries = [{"id": item.pk, "sourceVersion": "v1"} for item in files]
        for invalid in ([], [entries[0]] * 2, [{"id": files[0].pk, "source_version": "v1"}],
                        [entries[0] | {"extra": True}], entries + [{"id": "extra", "sourceVersion": "v1"}]):
            self.assertEqual(self.trash(*invalid).status_code, 400)
        self.assertEqual(self.trash(*entries).json(), {"deletedIds": [item.pk for item in files], "failedIds": []})
        self.assertEqual(SourceObject.objects.filter(status="deleted", deletedFromStatus="ready").count(), 1000)
        self.assertEqual(self.restore(entries[0], True).status_code, 400)


class SourceFileTrashSchemaTests(SimpleTestCase):
    def test_openapi_publishes_write_contracts(self):
        from api.urls import api

        schema = api.get_openapi_schema()
        base = "/api/workspaces/{workspace_id}/sources/{source_id}/objects"
        for path in ("/trash", "/{object_id}/restore"):
            operation = schema["paths"][base + path]["post"]
            self.assertTrue({200, 400, 403, 404, 409, 410} <= operation["responses"].keys())
        models = schema["components"]["schemas"]
        self.assertEqual(models["TrashSourceFilesRequest"]["properties"]["objects"]["maxItems"], 1000)
        self.assertEqual(set(models["SourceFileSelection"]["required"]), {"id", "sourceVersion"})
        self.assertEqual(models["RestoreSourceFileRequest"]["required"], ["deletionGeneration"])
