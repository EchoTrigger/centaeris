"""An exact-key GC decision cannot be undone by a late snapshot publisher."""
import hashlib
import io
from uuid import uuid4

from django.db import transaction
from django.test import TransactionTestCase
from django.utils import timezone

from .models import Session, StorageCleanupRetry, WorkspaceSnapshotObject, WorkspaceSnapshotUpload
from .test_execution_publication_fencing import ExecutionPublicationFixture
from .storage_gc_retry import claim_storage_key,clean_storage_key
from .workspace_snapshot_publication import (
    SessionWorkspaceError, finish_upload, mark_published, register_upload, require_upload_live,
    validate_archived_upload,
)


class WorkspaceSnapshotPublicationTests(ExecutionPublicationFixture, TransactionTestCase):
    serialized_rollback = True

    def key(self, snapshot):
        return (f"workspaces/{self.session.workspace_id}/sessions/{self.session.pk}/snapshots/1/"
                f"{hashlib.sha256(snapshot).hexdigest()}.snapshot")

    def tombstone(self, key):
        with transaction.atomic():
            Session.objects.select_for_update().get(pk=self.session.pk)
            object, _ = WorkspaceSnapshotObject.objects.get_or_create(
                keyDigest=hashlib.sha256(key.encode()).hexdigest(),
                defaults={"storageKey": key, "session": self.session, "kind": "snapshot"})
            object.state, object.collectedAt = "collected", timezone.now()
            object.save(update_fields=["state", "collectedAt", "updatedAt"])

    def begin_upload(self, owner=None):
        archive, snapshot = self._body(owner=owner)
        metadata = validate_archived_upload(io.BytesIO(archive), len(archive), self.run)
        key = self.key(snapshot)
        temporary = self.storage_root / f"{uuid4().hex}.tmp"
        with transaction.atomic():
            session = Session.objects.select_for_update().get(pk=self.session.pk)
            upload_id = register_upload(session, self.run, metadata, key, temporary)
        return key, upload_id

    def test_streamed_late_writer_cannot_recreate_a_tombstoned_final_key(self):
        key, old = self.begin_upload()
        self.tombstone(key)
        with self.assertRaisesMessage(SessionWorkspaceError, "session_workspace_publication_collected"):
            require_upload_live(old, key)
        self.assertFalse((self.storage_root / key).exists())

    def test_fresh_authorized_incarnation_rearms_legacy_cleaned_retry(self):
        _, snapshot = self._body()
        key = self.key(snapshot)
        StorageCleanupRetry.objects.create(keyDigest=hashlib.sha256(key.encode()).hexdigest(),
            storageKey=key, collector="workspaceSnapshot", state="cleaned", cleanedAt=timezone.now())
        _, current = self.begin_upload()
        require_upload_live(current, key)
        self.assertEqual(StorageCleanupRetry.objects.get(storageKey=key).state, "pending")

    def test_reopening_for_a_fresh_upload_does_not_revive_the_old_upload_token(self):
        key, old = self.begin_upload()
        self.tombstone(key)
        self._lease(self.replacement)
        _, replacement = self.begin_upload(owner=self.replacement)
        require_upload_live(replacement, key)
        with self.assertRaisesMessage(SessionWorkspaceError, "session_workspace_publication_collected"):
            require_upload_live(old, key)

    def test_old_gc_claim_cannot_unlink_a_fresh_object_incarnation(self):
        key, _ = self.begin_upload()
        self.tombstone(key)
        token = WorkspaceSnapshotObject.objects.get(storageKey=key).publicationToken
        claim = claim_storage_key(key, "workspaceSnapshot", publication_token=token)
        _, current = self.begin_upload()
        require_upload_live(current, key)
        path = self.storage_root / key
        path.parent.mkdir(parents=True)
        _, snapshot = self._body()
        path.write_bytes(snapshot)
        with self.assertRaisesMessage(RuntimeError, "storage_cleanup_lease_lost"):
            clean_storage_key(key, "workspaceSnapshot", lambda value: (self.storage_root / value).unlink(),
                              claim=claim, publication_token=token)
        self.assertEqual(path.read_bytes(), snapshot)
        retry = StorageCleanupRetry.objects.get(storageKey=key)
        self.assertEqual(retry.state, "pending")
        self.assertNotEqual(retry.publicationToken, token)

    def test_deleted_sessions_and_unverified_baselines_cannot_reintroduce_collected_bytes(self):
        key, _ = self.begin_upload()
        self.tombstone(key)
        Session.objects.filter(pk=self.session.pk).update(workspaceBaselineKnown=False)
        with self.assertRaisesMessage(SessionWorkspaceError, "session_workspace_baseline_conflict"):
            self.begin_upload()
        Session.objects.filter(pk=self.session.pk).update(status="deleted", deletedAt=timezone.now())
        with self.assertRaisesMessage(SessionWorkspaceError, "session_workspace_publication_identity_invalid"):
            self.begin_upload()
        self.assertEqual(WorkspaceSnapshotObject.objects.get(storageKey=key).state, "collected")

    def test_successful_upload_records_durable_final_and_temporary_ownership(self):
        key, current = self.begin_upload()
        require_upload_live(current, key)
        mark_published(current, "committed")
        finish_upload(current)
        _, snapshot = self._body()
        upload = WorkspaceSnapshotUpload.objects.get(agent_run=self.run, finalObject__kind="snapshot")
        self.assertEqual(upload.finalObject.storageKey, self.key(snapshot))
        self.assertEqual((upload.jobId, upload.leaseOwner, upload.authorizationDigest, upload.state),
            (self.job_id, self.owner, self.authorization.digest, "committed"))
        self.assertIsNotNone(upload.finishedAt)
        self.assertFalse((self.storage_root / upload.temporaryObject.storageKey).exists())

    def test_finish_upload_records_completion_for_nonempty_abandoned_upload(self):
        _, snapshot = self._body(content=b"nonempty snapshot publication")
        temporary = self.storage_root / "unfinished.snapshot"
        temporary.write_bytes(snapshot)
        with transaction.atomic():
            Session.objects.select_for_update().get(pk=self.session.pk)
            upload_id = register_upload(self.session, self.run, {
                "jobId": self.job_id, "leaseOwner": self.owner,
                "authorizationDigest": self.authorization.digest,
            }, self.key(snapshot), temporary)
        temporary.unlink()

        finish_upload(upload_id)

        upload = WorkspaceSnapshotUpload.objects.select_related("temporaryObject", "finalObject").get(pk=upload_id)
        self.assertEqual(upload.state, "abandoned")
        self.assertIsNotNone(upload.finishedAt)
        self.assertEqual(upload.temporaryObject.session_id, self.session.pk)
        self.assertEqual(upload.temporaryObject.state, "collected")
        self.assertIsNotNone(upload.temporaryObject.collectedAt)
        self.assertEqual(upload.finalObject.state, "live")
