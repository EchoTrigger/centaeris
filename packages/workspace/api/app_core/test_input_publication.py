"""Exercise the attachment publication boundary on accepted Web runs."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest.mock import patch

from botocore.exceptions import ReadTimeoutError
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from .artifact_publish import ArtifactPublishError, publish_input_artifact
from .artifact_storage_test_fixtures import install_artifact_client
from .assets import DeferredInputResolutionError
from .chat_inputs import recheck_inputs, supplement
from .models import (
    AgentRun, Artifact, ArtifactPublication, SessionAssetLink, UserLibraryObject, WorkspaceGroup, WorkspaceMembership,
)
from .supplement_inputs import capture_supplement_inputs
from .test_quota_dispatch import create_model
from .test_shared_material_retrieval import SharedMaterialFixture
from .test_workspace_run_lease import WebRunFixture
from .workspace_chat import append_locked
from .workspace_run_lease import WorkspaceLeaseLost, claim_workspace_run, guard_workspace_run


DATA = bytes(range(256)) * 300
CALL = "workspace:" + "1" * 64


class InputPublicationFixture(WebRunFixture):
    def setUp(self):
        super().setUp()
        self.model = create_model(self.workspace)
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(MEDIA_ROOT=str(self.root)))
        self.store = install_artifact_client(self)
        response = self.client.post(self.submit_url, {
            "operationId": "publish", "text": "Return the uploaded file", "modelConfigRef": self.model.pk,
            "files": SimpleUploadedFile("data.bin", DATA, content_type="application/octet-stream"),
        })
        self.assertEqual(response.status_code, 202, response.content)
        self.assertFalse(AgentRun.objects.exclude(allocation_state="neverAllocated").exists())
        self.lease = claim_workspace_run(response.json()["agentRunId"])
        self.run_row = AgentRun.objects.get(pk=self.lease.run_id)
        self.ref, = self.run_row.authorization.payload["messageAssetRefs"]


@override_settings(WORKSPACE_EXECUTOR="worker")
class InputPublicationTests(SharedMaterialFixture, InputPublicationFixture, TransactionTestCase):
    serialized_rollback = True

    def intent(self, ref, call=CALL):
        with guard_workspace_run(self.lease) as run:
            append_locked(run, ("tool_call", {
                "callId": call, "toolName": "publish_artifact", "providerId": "workspace",
                "displayTarget": "publish_artifact", "normalizedInput": {"input_ref": ref},
            }))

    def publish(self, ref=None, call=CALL):
        return publish_input_artifact(self.lease, call, ref or self.ref, recheck_inputs)

    def assert_one_copy(self, receipt):
        artifact = Artifact.objects.get()
        publication = ArtifactPublication.objects.get()
        self.assertEqual((artifact.status, publication.status), ("published", "published"))
        self.assertEqual(receipt["artifactRef"], f"artifact:{artifact.pk}")
        self.assertEqual(receipt["publicationId"], publication.pk)
        self.assertEqual(receipt["sha256"], "sha256:" + sha256(DATA).hexdigest())
        self.assertEqual(list(self.store.objects[artifact.storageKey]), [artifact.storageVersionId])
        saved = UserLibraryObject.objects.get(objectKind="savedArtifact")
        self.assertEqual((self.root / saved.storageKey).read_bytes(), DATA)

    def test_lost_storage_then_tool_reply_replay_only_the_committed_bytes(self):
        self.intent(self.ref)
        put = self.store.put_object

        def lose_reply(**kwargs):
            self.assertFalse(connection.in_atomic_block)
            put(**kwargs)
            raise ReadTimeoutError(endpoint_url="http://storage.invalid")

        with patch.object(self.store, "put_object", side_effect=lose_reply) as writes:
            first = self.publish()
            self.assertEqual(self.publish(), first)
            writes.assert_called_once()
        self.assert_one_copy(first)
        artifact = Artifact.objects.get()
        self.store.objects[artifact.storageKey][artifact.storageVersionId] = (DATA[::-1], {})
        with self.assertRaisesMessage(ArtifactPublishError, "artifact_storage_integrity_mismatch"):
            self.publish()

    def test_reject_uncommitted_call_and_different_content_before_storage(self):
        with self.assertRaisesMessage(ArtifactPublishError, "artifact_scope_mismatch"):
            self.publish()
        self.intent(self.ref)
        item = SessionAssetLink.objects.get(pk=self.ref).userLibraryObject
        (self.root / item.storageKey).write_bytes(DATA[::-1])
        with self.assertRaisesMessage(ArtifactPublishError, "artifact_input_unavailable"):
            self.publish()
        self.assertFalse(self.store.objects)
        self.assertFalse(ArtifactPublication.objects.filter(status="published").exists())

    def test_supplement_must_be_consumed_and_cannot_replace_another_call_input(self):
        result = self.client.post(f"/api/sessions/{self.run_row.session_id}/uploads", {
            "files": SimpleUploadedFile("other.bin", b"other", content_type="application/octet-stream"),
        })
        self.assertEqual(result.status_code, 201, result.content)
        other = SessionAssetLink.objects.exclude(pk=self.ref).get().pk
        supplement(self.run_row, "more", "Add", capture_supplement_inputs(self.run_row, [other]))
        self.intent(other)
        with self.assertRaisesMessage(ArtifactPublishError, "artifact_scope_mismatch"):
            self.publish(other)
        with guard_workspace_run(self.lease) as run:
            append_locked(run, ("workspace_continue", {"attemptId": "next", "supplementIds": ["more"]}))
        with self.assertRaisesMessage(ArtifactPublishError, "artifact_scope_mismatch"):
            self.publish(other)
        later = "workspace:" + "2" * 64
        self.intent(other, later)
        self.assertEqual(self.publish(other, later)["filename"], "other.bin")
        with self.assertRaisesMessage(ArtifactPublishError, "artifact_scope_mismatch"):
            self.publish(self.ref, later)
        self.assertEqual(ArtifactPublication.objects.count(), 1)

    def test_shared_read_grant_does_not_create_a_permanent_personal_copy(self):
        self.session = self.run_row.session
        self.group = WorkspaceGroup.objects.create(workspace=self.workspace, name="Readers", createdBy=self.user)
        self.group.members.add(WorkspaceMembership.objects.get(pk=self.run_row.membership_ref))
        self.source = self.new_source("Read only")
        self.grant_source(self.source)
        ref = self.attach_source(self.file("shared.txt", text="restricted")).pk
        supplement(self.run_row, "more", "Read", capture_supplement_inputs(self.run_row, [ref]))
        with guard_workspace_run(self.lease) as run:
            append_locked(run, ("workspace_continue", {"attemptId": "next", "supplementIds": ["more"]}))
        self.intent(ref)
        with self.assertRaisesMessage(ArtifactPublishError, "artifact_scope_mismatch"):
            self.publish(ref)
        self.assertFalse(Artifact.objects.exists())
        self.assertFalse(self.store.objects)

    def test_lease_expires_during_library_copy_and_successor_resumes_same_version(self):
        self.intent(self.ref)
        save = default_storage.save
        before = {p for p in self.root.rglob("*") if p.is_file()}

        def expire(*args, **kwargs):
            self.assertFalse(connection.in_atomic_block)
            name = save(*args, **kwargs)
            AgentRun.objects.filter(pk=self.run_row.pk).update(lease_expires_at=timezone.now())
            return name

        with patch.object(default_storage, "save", side_effect=expire), self.assertRaises(WorkspaceLeaseLost):
            self.publish()
        self.assertEqual(before, {p for p in self.root.rglob("*") if p.is_file()})
        self.assertEqual(ArtifactPublication.objects.get().status, "staging")
        self.lease = claim_workspace_run(self.run_row.pk)
        with patch.object(self.store, "put_object", side_effect=AssertionError("duplicate PUT")):
            self.assert_one_copy(self.publish())

    def test_permission_revoked_during_storage_blocks_publication(self):
        self.intent(self.ref)

        put = self.store.put_object

        def revoke(**kwargs):
            response = put(**kwargs)
            SessionAssetLink.objects.get(pk=self.ref).delete()
            return response

        with patch.object(self.store, "put_object", side_effect=revoke), \
                patch.object(default_storage, "save", side_effect=AssertionError("revoked library copy")), \
                self.assertRaisesMessage(DeferredInputResolutionError, "asset_unavailable"):
            self.publish()
        self.assertEqual(ArtifactPublication.objects.get().status, "staging")
        self.assertFalse(UserLibraryObject.objects.filter(objectKind="savedArtifact").exists())

    def test_simultaneous_confirmation_of_one_conditional_write(self):
        self.intent(self.ref)
        written = Event()
        barrier = Barrier(2, timeout=10)
        read = self.store.get_object

        def simultaneous(**kwargs):
            written.set()
            barrier.wait()
            return read(**kwargs)

        def attempt():
            try:
                return self.publish()
            finally:
                connections.close_all()

        with patch.object(self.store, "put_object", wraps=self.store.put_object) as writes, \
                patch.object(self.store, "get_object", side_effect=simultaneous), ThreadPoolExecutor(2) as pool:
            first = pool.submit(attempt)
            # The second observer starts after PUT, before the first acknowledgement.
            self.assertTrue(written.wait(10))
            second = pool.submit(attempt)
            self.assertEqual(first.result(), second.result())
            writes.assert_called_once()
        self.assert_one_copy(first.result())
        self.assertEqual(sum(p.is_file() for p in self.root.rglob("*")), 2)
