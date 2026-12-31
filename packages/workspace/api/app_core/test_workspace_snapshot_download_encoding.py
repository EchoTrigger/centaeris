"""Historical encodings and archive mappings must agree with the exact bytes."""
import hashlib
import json
from pathlib import Path

from django.utils import timezone

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import TransactionTestCase

from . import test_execution_publication_fencing as fixtures
from .agent_run_authorization_factory import create_agent_run_authorization
from .models import AgentRun, Session, WorkspaceSnapshotMigration, WorkspaceSnapshotObject
from .workspace_snapshot import validate_snapshot_stream
from .workspace_snapshot_roots import archived_snapshot_identity, validate_roots, WorkspaceRootsUnavailable
from .workspace_snapshot_publication import key_digest


class WorkspaceSnapshotDownloadEncodingTests(fixtures.ExecutionPublicationFixture,TransactionTestCase):
    serialized_rollback=True

    def download_head(self,encoding):
        vector=json.loads((Path(__file__).resolve().parents[4]/"tests/workspace/fixtures/workspace_archive/v1/valid.json").read_text(encoding="utf-8"))
        snapshot=bytes.fromhex(vector[encoding+"Hex"])
        sha="sha256:"+hashlib.sha256(snapshot).hexdigest()
        key=f"workspaces/{self.session.workspace_id}/sessions/{self.session.pk}/snapshots/1/{sha[7:]}.snapshot"
        default_storage.save(key,ContentFile(snapshot))
        Session.objects.filter(pk=self.session.pk).update(workspaceGeneration=1,workspaceStorageKey=key,
            workspaceSnapshotSha256=sha,workspaceSnapshotEncoding=encoding,workspaceSnapshotSizeBytes=len(snapshot),
            workspaceExpandedSizeBytes=sum(file["sizeBytes"] for file in vector["manifest"]["files"]),
            workspaceFileCount=len(vector["manifest"]["files"]),workspaceLastAdvancedAgentRun=self.run)
        self.session.refresh_from_db()
        AgentRun.objects.filter(pk=self.run.pk).update(status="completed")
        reader=AgentRun.objects.create(session=self.session,workspace=self.run.workspace,user=self.run.user,
            modelConfig=self.run.modelConfig,prompt="restore exact stored bytes",status="running")
        grant=create_agent_run_authorization(reader,image_digest="sha256:"+"a"*64)
        descriptor = grant.payload["sessionWorkspace"]
        self.assertEqual(descriptor["snapshotSha256"], sha)
        self.assertEqual(descriptor["snapshotSizeBytes"], len(snapshot))
        with default_storage.open(key, "rb") as stored:
            validate_snapshot_stream(stored, descriptor | {"encoding": self.session.workspaceSnapshotEncoding})
        with default_storage.open(key, "rb") as stored:
            self.assertEqual(stored.read(), snapshot)
        self.session.refresh_from_db()
        self.assertEqual((self.session.workspaceGeneration, self.session.workspaceSnapshotEncoding,
                          self.session.workspaceStorageKey), (1, encoding, key))

    def test_locked_frame_identity_is_preserved(self):
        self.download_head("frameV1")

    def test_locked_archive_preserves_original_compressed_identity(self):
        self.download_head("tarZstdV1")

    def test_mapped_archive_keeps_the_original_checkpoint_identity(self):
        _, archive, archive_key = self._checkpoint_download_body()
        new = validate_roots(self.session, self.workspace_root_manifest)["roots"][0]
        with self.assertRaisesMessage(WorkspaceRootsUnavailable, "execution_workspace_encoding_unavailable"):
            archived_snapshot_identity(self.session, new)
        obj = WorkspaceSnapshotObject.objects.create(keyDigest=key_digest(archive_key),
            storageKey=archive_key, session=self.session, kind="snapshot", registered=True, snapshotEncoding="tarZstdV1")
        self.assertEqual(archived_snapshot_identity(self.session, new), {"snapshotEncoding": "tarZstdV1"})
        original_sha = "sha256:" + "1" * 64
        original_key = archive_key.rsplit("/", 1)[0] + "/" + original_sha[7:] + ".snapshot"
        source = WorkspaceSnapshotObject.objects.create(keyDigest=key_digest(original_key),
            storageKey=original_key, session=self.session, kind="snapshot", registered=True,
            snapshotEncoding="fileManifestV1", state="collected", collectedAt=timezone.now())
        mapping = WorkspaceSnapshotMigration.objects.create(source=source,
            archive=obj, sourceSizeBytes=300,
            archiveSizeBytes=len(archive), expandedSizeBytes=new["expandedSizeBytes"], fileCount=new["fileCount"])
        original = {"snapshotSha256": original_sha, "snapshotSizeBytes": mapping.sourceSizeBytes,
            "expandedSizeBytes": new["expandedSizeBytes"], "fileCount": new["fileCount"], "objectRef": original_key}
        resolved = archived_snapshot_identity(self.session, original)
        self.assertEqual((resolved["originalSnapshotSha256"], resolved["originalSnapshotSizeBytes"]),
                         (original_sha, 300))
        self.assertEqual((resolved["snapshotSha256"], resolved["snapshotSizeBytes"]),
                         ("sha256:" + hashlib.sha256(archive).hexdigest(), len(archive)))
        self.assertEqual(resolved["objectRef"], archive_key)
        with default_storage.open(resolved["objectRef"], "rb") as stored:
            validate_snapshot_stream(stored, new | resolved | {"encoding": resolved["snapshotEncoding"]})
        WorkspaceSnapshotMigration.objects.filter(pk=mapping.pk).update(fileCount=2)
        with self.assertRaisesMessage(WorkspaceRootsUnavailable, "execution_workspace_migration_unavailable"):
            archived_snapshot_identity(self.session, original)
