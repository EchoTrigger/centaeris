"""Original files follow the accepted identity and the reader's current authority."""
from tempfile import TemporaryDirectory
from uuid import uuid4

from asgiref.sync import async_to_sync
from django.conf import settings
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone

from .artifact_storage_test_fixtures import install_artifact_client
from .assets import DeferredInputResolutionError
from .deferred_input import resolved_input_storage
from .http.downloads import _select_source_object_download, _stream_selected
from .library_text import save_text
from .models import AgentRun, Artifact, ModelConfig, Session, SessionAssetLink, SourceObject, Workspace, WorkspaceMembership
from .supplement_inputs import capture_supplement_inputs
from .test_personal_library_materials import PersonalLibraryMaterialFixture
from .test_source_word_ingestion import WordSourceFixture
from .testing import create_session
from .tests import streaming_response_bytes


@override_settings(WORKSPACE_EXECUTOR="worker")
class SourceAttachmentTests(WordSourceFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.first = self.upload(b"version one")
        self.reader = self.member_client("read")
        self.user = self.grant.workspaceGroup.members.get().user
        self.session = create_session(workspace=self.workspace, owner=self.user)
        self.link = self.attach()
        self.url = f"/api/source-objects/{self.first['objectId']}/download"
        self.original = self.url + "?attachmentId=" + self.link
        model = ModelConfig.objects.create(displayName="File reader")
        accepted = self.reader.post(
            f"/api/workspaces/{self.workspace.pk}/sessions/{self.session.pk}/messages",
            {"text": "Read the original", "operationId": "read-original", "modelConfigRef": model.pk,
             "attachmentRefs": [self.link]}, content_type="application/json",
        )
        self.assertEqual(accepted.status_code, 202, accepted.content)
        self.run = AgentRun.objects.get(pk=accepted.json()["agentRunId"])
        self.assertEqual(self.run.allocation_state, "neverAllocated")
        self.upload(b"version two", name="replacement.docx")

    def attach(self):
        response = self.reader.post(
            f"/api/sessions/{self.session.pk}/assets",
            {"assetKind": "sourceObject", "assetId": self.first["objectId"]},
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()["asset"]["id"]

    def resolve(self):
        return resolved_input_storage(self.run, self.link, self.run.authorization.digest)

    def test_download_restore_and_supplement_preserve_each_generation(self):
        second = self.attach()
        self.assertNotEqual(self.link, second)
        self.assertEqual(streaming_response_bytes(self.reader.get(self.url)), b"version two")
        resolved, source = self.resolve()
        self.assertEqual(resolved["sourceVersion"], "1")
        with source.open() as stream:
            self.assertEqual(stream.read(), b"version one")
        self.assertEqual(capture_supplement_inputs(self.run, [self.link, second])[1]["inputIdentity"]["generation"], 2)
        response = self.reader.get(self.original)
        self.assertIn("Original.docx", response["Content-Disposition"])
        original = streaming_response_bytes(response)
        self.assertEqual(original, b"version one")
        denied = self.import_files(("sub/Report.DOCX", "Original.docx", original), client=self.reader)
        self.assertEqual(denied.status_code, 404)
        restored = self.upload(original)
        self.assertEqual((restored["objectId"], restored["contentGeneration"]), (self.first["objectId"], 3))
        for suffix, body in (("", original), (self.link, original), (second, b"version two")):
            path = self.url + ("?attachmentId=" + suffix if suffix else "")
            self.assertEqual(streaming_response_bytes(self.reader.get(path)), body)

    def test_missing_or_changed_revision_never_falls_back_to_head(self):
        revisions = SourceObject.objects.get(pk=self.first["objectId"]).revisions
        revision = revisions.get()
        for replacement in (b"wrong bytes", b"truncated", b"version one!"):
            with default_storage.open(revision.storageKey, "wb") as handle:
                handle.write(replacement)
            self.assertEqual(self.reader.get(self.original).status_code, 409)
            with self.assertRaisesRegex(DeferredInputResolutionError, "stale_generation"):
                capture_supplement_inputs(self.run, [self.link])
        for field, wrong in (("sha256", "sha256:" + "a" * 64), ("sizeBytes", 100)):
            revisions.update(**{field: wrong})
            self.assertEqual(self.reader.get(self.original).json()["error"], "attachment_source_stale")
            with self.assertRaisesRegex(DeferredInputResolutionError, "stale_generation"):
                self.resolve()
            revisions.update(**{field: getattr(revision, field)})
        revision.delete()
        self.assertEqual(self.reader.get(self.original).status_code, 409)
        with self.assertRaisesRegex(DeferredInputResolutionError, "stale_generation"):
            self.resolve()

    def test_revocation_between_selection_and_dispatch_withholds_bytes(self):
        selected = async_to_sync(_select_source_object_download)(self.user.pk, self.first["objectId"], self.link)
        self.grant.delete()
        self.assertEqual(async_to_sync(_stream_selected)(selected).status_code, 409)
        self.assertEqual(self.reader.get(self.original).status_code, 404)
        with self.assertRaisesRegex(DeferredInputResolutionError, "access_revoked"):
            self.resolve()

    def test_valid_grants_do_not_bridge_workspaces(self):
        other = Workspace.objects.create(name="Other", createdBy=self.user)
        WorkspaceMembership.objects.create(workspace=other, user=self.user, role="owner")
        SessionAssetLink.objects.filter(pk=self.link).update(workspace=other)
        self.assertEqual(self.reader.get(self.original).status_code, 404)
        with self.assertRaisesRegex(DeferredInputResolutionError, "asset_unavailable"):
            self.resolve()


class PersonalAttachmentTests(PersonalLibraryMaterialFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(override_settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        self.client.force_login(self.user)

    def upload(self, name, body):
        response = self.client.post(f"/api/sessions/{self.session.pk}/uploads", {
            "files": SimpleUploadedFile(name, body, content_type="application/octet-stream"),
        })
        self.assertEqual(response.status_code, 201, response.content)
        return SessionAssetLink.objects.get(pk=response.json()["assets"][0]["id"])

    def test_same_name_upload_and_reuse_preserve_independent_bodies(self):
        first = self.upload("report.xlsx", b"PK\x00one")
        second = self.upload("report.xlsx", b"PK\x00two")
        self.assertNotEqual(first.userLibraryObject_id, second.userLibraryObject_id)
        self.assertEqual(self.upload("report.xlsx", b"PK\x00one"), first)
        for link, body in ((first, b"PK\x00one"), (second, b"PK\x00two")):
            path = f"/api/library/{link.userLibraryObject_id}/download?attachmentId={link.pk}"
            self.assertEqual(streaming_response_bytes(self.client.get(path)), body)
            with default_storage.open(link.userLibraryObject.storageKey, "wb") as handle:
                handle.write(b"PK\x00bad")
            self.assertEqual(self.client.get(path).status_code, 409)

    def test_pending_session_purge_revokes_links_and_published_artifact_only(self):
        link = self.upload("data.bin", b"exact")
        run = self.new_run(message_refs=[link.pk])
        store = install_artifact_client(self)
        locator = store.seed("artifacts/data.bin", b"exact")
        artifact = Artifact.objects.create(
            workspace=self.workspace, session=self.session, agent_run=run, createdBy=self.user,
            displayName="data.bin", safeFilename="data.bin", sizeBytes=5, sha256=link.capturedSha256,
            storageKey=locator.key, storageVersionId=locator.version_id, storageWriteStarted=True,
            status="published", publishedAt=timezone.now(),
        )
        published = f"/api/artifacts/{artifact.pk}/download"
        personal = f"/api/library/{link.userLibraryObject_id}/download"
        self.assertEqual(streaming_response_bytes(self.client.get(published)), b"exact")
        store.objects[locator.key][locator.version_id] = (b"wrong", {})
        self.assertEqual(self.client.get(published).status_code, 409)
        Session.objects.filter(pk=self.session.pk).update(purgeRequestedAt=timezone.now())
        self.assertEqual(self.client.get(published).status_code, 404)
        self.assertEqual(self.client.get(personal + "?attachmentId=" + link.pk).status_code, 404)
        self.assertEqual(streaming_response_bytes(self.client.get(personal)), b"exact")
        with self.assertRaisesRegex(DeferredInputResolutionError, "asset_unavailable"):
            resolved_input_storage(run, link.pk, run.authorization.digest)

    def test_same_size_corruption_is_rejected_on_initial_internal_read(self):
        link = self.upload("data.bin", b"exact")
        run = self.new_run(message_refs=[link.pk])
        with default_storage.open(link.userLibraryObject.storageKey, "wb") as handle:
            handle.write(b"wrong")
        response = self.client.post("/internal/agent-runs/read-input", {
            "schema": "runtime.deferred_input.read.v1", "agentRunId": run.pk,
            "authorizationDigest": run.authorization.digest, "inputRef": link.pk,
            "sourceVersion": "1", "sha256": link.capturedSha256,
        }, content_type="application/json", HTTP_X_INTERNAL_TOKEN=settings.INTERNAL_API_TOKEN)
        self.assertEqual(response.status_code, 409)

    def test_remapped_attachment_retains_only_the_accepted_file_revision(self):
        link = self.upload("raw.txt", b"first")
        file = link.userLibraryObject
        link.delete()
        descriptor, _ = self.prepare(self.new_run(), file)
        link = self.attach(file)
        run = self.new_run(message_refs=[link.pk])
        ref = descriptor["inputRef"]
        self.assertEqual(run.authorization.payload["messageAssetRefs"], [ref])
        save_text(self.user, file.pk, save_id=uuid4().hex, base_generation=1, text="second")
        resolved, source = resolved_input_storage(run, ref, run.authorization.digest)
        self.assertEqual(resolved, descriptor)
        with source.open() as stream:
            self.assertEqual(stream.read(), b"first")
        link.delete()
        with self.assertRaisesRegex(DeferredInputResolutionError, "stale_generation"):
            resolved_input_storage(run, ref, run.authorization.digest)
