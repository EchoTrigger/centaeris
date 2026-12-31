from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, transaction
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from . import deleted_resource_gc, source_material_ingestion
from .assets import register_derived_resource
from .material_contract import KnowledgeError, sha256_bytes
from .material_identity import processing_spec_digest, representation_id
from .material_leases import LeaseLost, claim, renew
from .material_task_source import resolve_task_source
from .models import (
    AgentRun,
    DerivedRepresentation,
    MaterialOperation,
    MaterialProcessingTask,
    MaterialProcessor,
    ProcessingSpecification,
    Source,
    SourceGrant,
    SourceObject,
    Workspace,
    WorkspaceGroup,
    WorkspaceMembership,
)
from .material_test_support import processing_specification


class WordSourceFixture:
    def setUp(self):
        directory = TemporaryDirectory(prefix="word-source-unit-")
        self.addCleanup(directory.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=directory.name))
        self.storage_root = Path(directory.name)
        self.owner = get_user_model().objects.create_user(username="word-source-owner")
        self.workspace = Workspace.objects.create(name="Word Source", createdBy=self.owner)
        WorkspaceMembership.objects.create(workspace=self.workspace, user=self.owner, role="owner")
        self.source = Source.objects.create(
            workspace=self.workspace, name="Word filings", sourceType="fileTree", createdBy=self.owner,
        )
        self.specification = self.new_specification()
        self.processor = MaterialProcessor.objects.create(name="document", specification=self.specification)
        self.client.force_login(self.owner)
        self.base = f"/api/workspaces/{self.workspace.pk}/sources/{self.source.pk}"

    def new_specification(self, image="a"):
        specification = {**processing_specification(), "executionImageDigest": "sha256:" + image * 64}
        return ProcessingSpecification.objects.create(
            specDigest=processing_spec_digest(specification), payload=specification,
        )

    def import_files(self, *files, client=None, **extra):
        return (client or self.client).post(f"{self.base}/objects/import", {
            "files": [
                SimpleUploadedFile(name, content, content_type="image/png")
                for _, name, content in files
            ],
            "displayPaths": [path for path, _, _ in files],
            **extra,
        })

    def index(self, *, client=None, **query):
        response = (client or self.client).get(f"{self.base}/objects/index", query)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def upload(self, content=b"Word fixture", path="sub/Report.DOCX", name="Original.docx"):
        response = self.import_files((path, name, content))
        self.assertEqual(response.status_code, 202, response.content)
        return response.json()["objects"][0]

    def stored_files(self):
        return {item.relative_to(self.storage_root).as_posix() for item in self.storage_root.rglob("*") if item.is_file()}

    def member_client(self, access=None):
        user = get_user_model().objects.create_user(username="word-source-member")
        membership = WorkspaceMembership.objects.create(workspace=self.workspace, user=user, role="member")
        group = WorkspaceGroup.objects.create(workspace=self.workspace, name="Word readers", createdBy=self.owner)
        group.members.add(membership)
        if access is not None:
            self.grant = SourceGrant.objects.create(
                workspace=self.workspace, source=self.source, workspaceGroup=group,
                accessLevel=access, createdBy=self.owner,
            )
        client = Client()
        client.force_login(user)
        return client

    def publish_representation(self, item, representation_key):
        key = default_storage.save(f"derived/{item.pk}.md", ContentFile(b"indexed"))
        register_derived_resource(item, "storageObject", key)
        return DerivedRepresentation.objects.create(
            representationId=representation_key, ownerKind="sourceObject", ownerId=item.pk,
            ownerContentGeneration=item.contentGeneration, ownerSha256=item.sha256,
            processingSpecification=self.specification, pageCount=1, canonicalTextKey=key,
            canonicalTextSizeBytes=7, canonicalTextSha256=sha256_bytes(b"indexed"),
            manifest={"pages": []},
        )


class WordSourceIngestionTests(WordSourceFixture, TestCase):
    @patch.dict("os.environ", {"MATERIAL_BROKER_URL": "redis://broker:6379/0"})
    @patch("app_core.material_dispatch._publish")
    def test_batch_persists_exact_platform_inputs_without_a_run_and_replays_once(self, publish):
        files = (
            ("reports/Report.DOCX", "From Mail.docx", b"one"),
            ("archive/Report.DOC", "Older.doc", b"two"),
            ("another/Report.DOCX", "Also from Mail.docx", b"one"),
            ("reports/Scan.PDF", "Scan.pdf", b"pdf fixture"),
            ("notes/Plain.txt", "Plain.TXT", "纯文本".encode()),
            ("notes/Guide.MD", "Guide.md", b"# Guide"),
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.import_files(*files)
            self.assertEqual(response.status_code, 202, response.content)
            publish.assert_not_called()
        result = response.json()
        self.assertEqual(result["processingSpecDigest"], self.specification.pk)
        self.assertEqual([row["displayPath"] for row in result["objects"]], [item[0] for item in files])
        self.assertFalse(AgentRun.objects.exists())
        self.assertFalse(MaterialOperation.objects.exists())
        self.assertEqual(MaterialProcessingTask.objects.count(), len(files))

        self.assertCountEqual(self.index()["objects"], result["objects"])
        expected_types = {
            ".doc": "application/msword",
            ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            ".pdf": "application/pdf",
            ".txt": "text/plain",
            ".md": "text/markdown",
        }
        for (path, name, contents), row in zip(files, result["objects"], strict=True):
            item = SourceObject.objects.get(pk=row["objectId"])
            task = MaterialProcessingTask.objects.get(payload__inputIdentity__ownerId=item.pk)
            self.assertEqual(task.executionBackend, "platform")
            self.assertEqual(task.status, "pending")
            self.assertEqual(item.displayPath, path)
            self.assertEqual(item.displayName, name)
            self.assertEqual(item.contentType, expected_types[Path(name).suffix.lower()])
            self.assertEqual(row["sourceVersion"], f"1:{sha256_bytes(contents)}")
            self.assertEqual(row["contentGeneration"], 1)
            source = resolve_task_source(task)
            with source.content_source.open() as stream:
                self.assertEqual(stream.read(), contents)
        keys = self.stored_files()

        with self.captureOnCommitCallbacks(execute=True):
            replay = self.import_files(*files)
        self.assertEqual(replay.status_code, 202, replay.content)
        self.assertEqual(replay.json(), result)
        self.assertEqual(publish.call_count, len(files))
        self.assertEqual(MaterialProcessingTask.objects.count(), len(files))
        self.assertEqual(self.stored_files(), keys)

    def test_correcting_legacy_word_routing_preserves_original_name_and_fences_old_index(self):
        path = "legacy/Import.docx"
        name = "Original.docx"
        response = self.client.post(f"{self.base}/objects", {
            "displayPath": path, "file": SimpleUploadedFile(name, b"legacy", content_type="text/plain"),
        })
        self.assertEqual(response.status_code, 201, response.content)
        original = response.json()["object"]
        item = SourceObject.objects.get(pk=original["id"])
        original_key = item.storageKey
        legacy_representation = representation_id({
            "ownerKind": "sourceObject", "ownerId": item.pk, "generation": 1, "sha256": item.sha256,
        }, self.specification.pk)
        self.publish_representation(item, legacy_representation)
        self.assertEqual(self.index()["objects"][0]["state"], "indexed")

        imported = self.upload(b"legacy", path=path, name="Other.docx")
        self.assertEqual(imported["objectId"], original["id"])
        self.assertNotEqual(imported["sourceVersion"], original["sourceVersion"])
        self.assertEqual(imported["contentGeneration"], 2)
        self.assertEqual(imported["state"], "pending")
        self.assertEqual(self.index()["objects"][0], imported)
        item.refresh_from_db()
        self.assertEqual(item.displayName, name)
        self.assertEqual(item.sha256, sha256_bytes(b"legacy"))
        self.assertEqual(item.contentType, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        self.assertNotEqual(item.storageKey, original_key)
        revision = item.revisions.get(contentGeneration=1)
        self.assertEqual(revision.contentType, "text/plain")
        self.assertEqual(revision.storageKey, original_key)
        self.assertTrue(default_storage.exists(original_key))
        self.assertEqual(self.upload(b"legacy", path=path, name="Other.docx"), imported)

    def test_index_cursor_walks_each_current_word_object_once(self):
        self.source.status = "ready"
        self.source.save(update_fields=["status"])
        files = [
            SourceObject(workspace=self.workspace, source=self.source, objectType="file", status="ready",
                         displayPath=f"{index}.docx", displayName=f"{index}.docx", sourceVersion="legacy")
            for index in range(101)
        ]
        SourceObject.objects.bulk_create(files)
        first = self.index()
        self.assertEqual(len(first["objects"]), 100)
        self.assertIsNotNone(first["nextCursor"])
        second = self.index(cursor=first["nextCursor"])
        self.assertEqual(len(second["objects"]), 1)
        self.assertIsNone(second["nextCursor"])
        self.assertCountEqual(
            [row["objectId"] for row in first["objects"] + second["objects"]], [file.pk for file in files],
        )

    def test_replacement_fences_old_task_and_retains_originals_until_source_purge(self):
        first = self.upload(b"first")
        item = SourceObject.objects.get(pk=first["objectId"])
        original_key = item.storageKey
        task = MaterialProcessingTask.objects.get()
        representation = self.publish_representation(item, task.pk)
        self.assertEqual(self.index()["objects"][0]["state"], "indexed")

        second = self.upload(b"second")
        self.assertEqual(second["objectId"], first["objectId"])
        self.assertEqual(second["state"], "pending")
        self.assertEqual(second["contentGeneration"], 2)
        self.assertNotEqual(second["sourceVersion"], first["sourceVersion"])
        item.refresh_from_db()
        revision = item.revisions.get(contentGeneration=1)
        self.assertEqual(revision.sourceVersion, first["sourceVersion"])
        self.assertEqual(revision.storageKey, original_key)
        self.assertEqual(revision.displayName, item.displayName)
        self.assertEqual(revision.contentType, item.contentType)
        self.assertEqual(revision.sha256, sha256_bytes(b"first"))
        self.assertEqual(revision.sizeBytes, len(b"first"))
        with self.assertRaisesRegex(KnowledgeError, "material_source_identity_changed"):
            resolve_task_source(task)

        cutoff = timezone.now() + timedelta(seconds=1)
        deleted_resource_gc.collect_deleted_resource_gc(cutoff, False)
        self.assertFalse(default_storage.exists(representation.canonicalTextKey))
        self.assertFalse(DerivedRepresentation.objects.filter(pk=representation.pk).exists())
        self.assertTrue(default_storage.exists(original_key))
        self.assertTrue(default_storage.exists(item.storageKey))

        reverted = self.upload(b"first")
        self.assertEqual(reverted["objectId"], item.pk)
        self.assertEqual(reverted["contentGeneration"], 3)
        self.assertNotEqual(reverted["sourceVersion"], first["sourceVersion"])
        item.refresh_from_db()
        self.assertEqual(self.client.delete(self.base).status_code, 200)
        self.assertEqual(self.client.delete(f"{self.base}/trash").status_code, 200)
        cutoff = timezone.now()
        deleted_resource_gc.expire_trash(cutoff, False)
        deleted_resource_gc.collect_deleted_resource_gc(cutoff, False)
        self.assertEqual(self.stored_files(), set())

    def test_batch_validation_and_missing_processor_leave_no_state(self):
        for files, expected_error, options in [
            ((("valid.docx", "First.docx", b"one"), ("wrong.xlsx", "Sheet.xlsx", b"two")), "source_import_unsupported_type", {}),
            ((("wrong.txt", "First.docx", b"one"),), "source_import_unsupported_type", {}),
            ((("wrong.txt", "Notes.md", b"one"),), "source_import_unsupported_type", {}),
            ((("../wrong.docx", "First.docx", b"one"),), "source_import_path_invalid", {}),
            ((("/wrong.docx", "First.docx", b"one"),), "source_import_path_invalid", {}),
            ((("dup.docx", "First.docx", b"one"), ("dup.docx", "Second.docx", b"two")), "source_import_duplicate_path", {}),
            ((("good.docx", "First.docx", b"one"),), "source_import_file_mapping_invalid", {"displayPaths": ["good.docx", "extra.docx"]}),
            ((("good.docx", "First.docx", b"one"),), "source_import_fields_invalid", {"filePaths": ["good.docx"]}),
            ((("good.docx", "First.docx", b""),), "source_import_file_empty", {}),
        ]:
            with self.subTest(error=expected_error):
                response = self.import_files(*files, **options)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.json(), {"error": expected_error})

        self.processor.delete()
        response = self.import_files(("good.docx", "First.docx", b"one"))
        self.assertEqual(response.status_code, 503, response.content)
        self.assertEqual(response.json(), {"error": "material_processor_unavailable"})
        self.source.refresh_from_db()
        self.assertEqual(self.source.status, "processing")
        self.assertFalse(SourceObject.objects.exists())
        self.assertFalse(MaterialProcessingTask.objects.exists())
        self.assertEqual(self.stored_files(), set())

    @patch.dict("os.environ", {"MATERIAL_BROKER_URL": "redis://broker:6379/0"})
    @patch("app_core.material_dispatch._publish")
    def test_conflict_rolls_back_earlier_item_revision_and_task_and_deletes_staged_files(self, publish):
        row = self.upload(b"original")
        existing = SourceObject.objects.get(pk=row["objectId"])
        original_keys = self.stored_files()
        SourceObject.objects.create(
            workspace=self.workspace, source=self.source, objectType="directory",
            displayPath="directory.docx", displayName="directory.docx", status="ready", sourceVersion="1",
        )
        with self.captureOnCommitCallbacks(execute=True):
            response = self.import_files(
                (existing.displayPath, "Replacement.docx", b"changed"),
                ("directory.docx", "Invalid.docx", b"conflicting path"),
            )
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json(), {"error": "source_import_path_conflict"})
        publish.assert_not_called()
        existing.refresh_from_db()
        self.assertEqual(existing.contentGeneration, 1)
        self.assertFalse(existing.revisions.exists())
        self.assertEqual(MaterialProcessingTask.objects.count(), 1)
        self.assertEqual(self.stored_files(), original_keys)

    def test_permissions_and_revocation_during_upload_are_checked_before_acceptance(self):
        client = self.member_client("read")
        self.assertEqual(self.index(client=client)["objects"], [])
        self.assertEqual(self.import_files(("new.doc", "New.doc", b"word"), client=client).status_code, 404)
        self.grant.accessLevel = "write"
        self.grant.save(update_fields=["accessLevel"])

        store_upload = source_material_ingestion.store_upload

        def revoke_then_store(upload, area, **kwargs):
            self.grant.delete()
            return store_upload(upload, area, **kwargs)

        with patch.object(source_material_ingestion, "store_upload", side_effect=revoke_then_store):
            response = self.import_files(("new.doc", "New.doc", b"word"), client=client)
        self.assertEqual(response.status_code, 404, response.content)
        self.assertFalse(SourceObject.objects.exists())
        self.assertFalse(MaterialProcessingTask.objects.exists())
        self.assertEqual(self.stored_files(), set())

    def test_index_rows_exclude_files_added_after_read_grant_revocation(self):
        original = self.upload()
        reader = self.member_client("read")
        self.assertEqual(self.index(client=reader)["objects"], [original])

        def revoke_then_import():
            if self.grant.pk:
                self.grant.delete()
                self.upload(b"added after revocation", path="private.docx")
            return source_material_ingestion.document_specification()

        with patch("app_core.http.sources.document_specification", side_effect=revoke_then_import):
            self.assertEqual(self.index(client=reader)["objects"], [])
        self.assertEqual(len(self.index()["objects"]), 2)

    @patch.dict("os.environ", {"MATERIAL_BROKER_URL": "redis://broker:6379/0"})
    @patch("app_core.material_dispatch._publish")
    def test_retry_requeues_only_failed_current_task_and_preserves_lease_epoch(self, publish):
        row = self.upload()
        url = f"{self.base}/objects/{row['objectId']}/index/retry"
        task = MaterialProcessingTask.objects.get()
        first = claim(task.pk, "first-worker", 30)
        item = SourceObject.objects.get(pk=row["objectId"])
        self.assertEqual(self.index()["objects"][0]["state"], "running")
        self.assertEqual(self.client.post(url).status_code, 409)
        MaterialProcessingTask.objects.filter(pk=task.pk).update(
            status="failed", errorCode="worker stderr: /private/word.doc", leaseOwner="", leaseExpiresAt=None,
        )
        before = self.index()["objects"][0]
        self.assertEqual(before["attemptCount"], 1)
        self.assertEqual(before["state"], "failed")
        self.assertEqual(before["errorCode"], "material_processor_attempt_failed")

        read_client = self.member_client("read")
        self.assertEqual(read_client.post(url).status_code, 404)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url)
            publish.assert_not_called()
        self.assertEqual(response.status_code, 202, response.content)
        expected = {**row, "state": "pending", "attemptCount": 0, "errorCode": None}
        self.assertEqual(response.json()["object"], expected)
        publish.assert_called_once_with(task.pk)
        task.refresh_from_db()
        self.assertEqual(task.leaseEpoch, first.epoch)
        self.assertEqual(self.client.post(url).status_code, 409)
        second = claim(task.pk, "first-worker", 30)
        self.assertGreater(second.epoch, first.epoch)
        with self.assertRaises(LeaseLost):
            renew(first, 30)

        MaterialProcessingTask.objects.filter(pk=task.pk).update(status="completed")
        self.assertEqual(self.index()["objects"][0]["state"], "unindexed")
        self.publish_representation(item, task.pk)
        self.assertEqual(self.index()["objects"][0]["state"], "indexed")

        self.processor.specification = self.new_specification(image="b")
        self.processor.save(update_fields=["specification"])
        self.assertEqual(self.index()["objects"][0]["state"], "unindexed")
        original_keys = self.stored_files()
        with self.captureOnCommitCallbacks(execute=True):
            reindex = self.client.post(url)
        self.assertEqual(reindex.status_code, 202, reindex.content)
        self.assertEqual(reindex.json()["processingSpecDigest"], self.processor.specification_id)
        self.assertEqual(reindex.json()["object"], expected)
        current = MaterialProcessingTask.objects.get(payload__specDigest=self.processor.specification_id)
        self.assertNotEqual(current.pk, task.pk)
        self.assertEqual(current.payload["inputIdentity"], task.payload["inputIdentity"])
        self.assertEqual(publish.call_count, 2)
        publish.assert_called_with(current.pk)
        self.assertEqual(self.stored_files(), original_keys)

    def test_index_and_retry_use_supported_paths_and_require_canonical_metadata(self):
        cases = (
            ("notes/Legacy.MD", "Legacy.md", "text/markdown", None),
            ("reports/Mislabeled.pdf", "Mislabeled.pdf", "application/octet-stream", "source_index_unsupported_type"),
            ("notes/Mismatch.txt", "Mismatch.md", "text/plain", "source_index_unsupported_type"),
            ("archive/Sheet.xlsx", "Sheet.xlsx", "text/plain", "source_object_not_found"),
        )
        uploaded = []
        for path, name, content_type, error in cases:
            response = self.client.post(f"{self.base}/objects", {
                "displayPath": path,
                "file": SimpleUploadedFile(name, b"# Existing content", content_type=content_type),
            })
            self.assertEqual(response.status_code, 201, response.content)
            uploaded.append((response.json()["object"], error))

        index = {entry["objectId"]: entry for entry in self.index()["objects"]}
        self.assertCountEqual(index, [item["id"] for item, error in uploaded if error != "source_object_not_found"])
        self.assertTrue(all(entry["state"] == "unindexed" for entry in index.values()))
        original_keys = self.stored_files()
        for item, error in uploaded[1:]:
            with self.subTest(path=item["displayPath"]):
                url = f"{self.base}/objects/{item['id']}/index/retry"
                response = self.client.post(url)
                self.assertEqual(response.status_code, 404 if error == "source_object_not_found" else 409)
                self.assertEqual(response.json(), {"error": error})
        self.assertFalse(MaterialProcessingTask.objects.exists())

        item, _ = uploaded[0]
        url = f"{self.base}/objects/{item['id']}/index/retry"
        response = self.client.post(url)
        self.assertEqual(response.status_code, 202, response.content)
        expected = {**index[item["id"]], "state": "pending"}
        self.assertEqual(response.json(), {"object": expected, "processingSpecDigest": self.specification.pk})
        task = MaterialProcessingTask.objects.get()
        MaterialProcessingTask.objects.filter(pk=task.pk).update(
            status="failed", attemptCount=3, errorCode="material_processor_failed",
        )
        response = self.client.post(url)
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(response.json()["object"], expected)
        self.assertEqual(MaterialProcessingTask.objects.get().pk, task.pk)
        self.assertIn(expected, self.index()["objects"])
        self.assertEqual(self.stored_files(), original_keys)

    def test_poll_spanning_atomic_publication_never_reports_unindexed(self):
        row = self.upload()
        item = SourceObject.objects.get(pk=row["objectId"])
        task = MaterialProcessingTask.objects.get()
        published = False

        def finish_after_first_status_read(execute, sql, params, many, context):
            nonlocal published
            result = execute(sql, params, many, context)
            if (
                not published
                and sql.startswith("SELECT")
                and ("app_core_materialprocessingtask" in sql or "app_core_derivedrepresentation" in sql)
            ):
                published = True
                with transaction.atomic():
                    self.publish_representation(item, task.pk)
                    MaterialProcessingTask.objects.filter(pk=task.pk).update(status="completed")
            return result

        with connection.execute_wrapper(finish_after_first_status_read):
            observed = self.index()["objects"][0]
        self.assertTrue(published)
        self.assertIn(observed["state"], {"pending", "indexed"})
        self.assertEqual(self.index()["objects"][0]["state"], "indexed")

    def test_multipart_import_and_retry_require_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        response = self.import_files(("new.doc", "New.doc", b"word"), client=client)
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.json(), {"error": "csrf_failed"})
        row = self.upload()
        url = f"{self.base}/objects/{row['objectId']}/index/retry"
        response = client.post(url)
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.json(), {"error": "csrf_failed"})


class WordSourceOpenApiTests(SimpleTestCase):
    def test_routes_publish_multipart_shape_and_success_error_responses(self):
        from api.urls import api

        base = "/api/workspaces/{workspace_id}/sources/{source_id}/objects"
        paths = api.get_openapi_schema()["paths"]
        upload = paths[f"{base}/import"]["post"]
        multipart = upload["requestBody"]["content"]["multipart/form-data"]["schema"]
        self.assertEqual(multipart["required"], ["files", "displayPaths"])
        self.assertEqual(multipart["properties"]["files"]["items"], {"type": "string", "format": "binary"})
        self.assertEqual(multipart["properties"]["displayPaths"]["type"], "array")
        self.assertIn(202, upload["responses"])
        self.assertIn(404, upload["responses"])
        self.assertIn(503, upload["responses"])
        self.assertIn(200, paths[f"{base}/index"]["get"]["responses"])
        self.assertIn(202, paths[f"{base}/{{object_id}}/index/retry"]["post"]["responses"])
