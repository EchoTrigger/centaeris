"""Reachability, grace and ownership determine Session snapshot reclamation."""
from datetime import timedelta
import hashlib
import json
import os
import sys
from unittest import skipUnless
from unittest.mock import patch

from django.test import TransactionTestCase

from .agent_run_authorization_factory import create_agent_run_authorization
from .models import Session, WorkspaceSnapshotMigration, WorkspaceSnapshotObject, WorkspaceSnapshotUpload
from . import test_workspace_snapshot_gc as fixtures
from . import workspace_directory
from .workspace_snapshot_gc import collect_workspace_snapshot_gc
from .workspace_snapshot_publication import key_digest
from .workspace_snapshot_reachability_gc import _api_roots


class WorkspaceSnapshotReachabilityTests(TransactionTestCase):
    serialized_rollback = True
    create_owner = fixtures.WorkspaceSnapshotGcTests.create_owner
    store = fixtures.WorkspaceSnapshotGcTests.store
    snapshot = fixtures.WorkspaceSnapshotGcTests.snapshot
    checkpoint = fixtures.WorkspaceSnapshotGcTests.checkpoint

    def setUp(self):
        fixtures.WorkspaceSnapshotGcTests.setUp(self)
        self.old = self.now - timedelta(days=35)
        self.session, self.run = self.create_owner()
        self.manifest = {"schema":"runtime.workspace_snapshot.roots.v1","sessionId":self.session.pk,
            "sessionSequence":0,"authorityFingerprint":"sha256:"+"a"*64,"roots":[],"protectedAgentRunIds":[]}

    def collect(self, *, dry_run=False):
        return collect_workspace_snapshot_gc(self.now-timedelta(days=1),dry_run)

    @skipUnless(sys.platform == "linux", "requires Linux directory pins")
    def test_unlinked_native_upload_without_terminal_receipt_remains_protected(self):
        from .workspace_snapshot_publication import collect_key

        self.session, self.run = self.create_owner(purged=True)
        native = self.root / "native"
        version = native / "pool-1" / ("a" * 32)
        version.mkdir(parents=True)
        receipt = json.dumps({"schema": workspace_directory.RECEIPT_SCHEMA, "pool": "pool-1",
            "version": version.name, "expandedSizeBytes": 1, "fileCount": 1}).encode()
        (version / "receipt").write_bytes(receipt)
        os.utime(version, (self.old.timestamp(), self.old.timestamp()))
        prefix = f"workspaces/{self.workspace.pk}/sessions/{self.session.pk}/snapshots/1/"
        key = prefix + hashlib.sha256(receipt).hexdigest() + ".snapshot"
        final = collect_key(self.session, key, kind="snapshot")
        WorkspaceSnapshotObject.objects.filter(pk=final.pk).update(
            state="live", collectedAt=None, registered=True, snapshotEncoding="directoryV1",
        )
        temporary = collect_key(self.session, prefix + ".centaeris-immutable-abcdefgh.tmp", kind="temporary")
        upload = WorkspaceSnapshotUpload.objects.create(
            id="c" * 32, finalObject=final, temporaryObject=temporary, agent_run=self.run,
            jobId="finished", leaseOwner="lost", authorizationDigest="sha256:" + "0" * 64,
            finalPublicationToken=final.publicationToken, temporaryPublicationToken=temporary.publicationToken,
        )
        WorkspaceSnapshotUpload.objects.filter(pk=upload.pk).update(updatedAt=self.old)
        with (
            patch.dict(os.environ, {"CENTAERIS_WORKSPACE_DIRECTORY_ROOT": str(native),
                                   "CENTAERIS_WORKSPACE_DIRECTORY_POOL": "pool-1"}),
            patch.object(workspace_directory, "_TRUSTED_OWNER_UID", native.stat().st_uid),
        ):
            self.assertEqual(self.collect().failures, [])
        final.refresh_from_db()
        self.assertEqual(final.state, "live")
        self.assertTrue(version.exists())
        self.assertTrue(WorkspaceSnapshotUpload.objects.filter(pk=upload.pk).exists())

    def test_retained_historical_checkpoint_roots_its_whole_archive(self):
        original_key = self.checkpoint(content=b"legacy manifest")
        archive_key = self.checkpoint(content=b"complete archive")
        source = WorkspaceSnapshotObject.objects.create(keyDigest=key_digest(original_key),
            storageKey=original_key, session=self.session, kind="snapshot", snapshotEncoding="fileManifestV1")
        archive = WorkspaceSnapshotObject.objects.create(keyDigest=key_digest(archive_key),
            storageKey=archive_key, session=self.session, kind="snapshot", snapshotEncoding="tarZstdV1")
        WorkspaceSnapshotMigration.objects.create(source=source, archive=archive, sourceSizeBytes=15,
            archiveSizeBytes=16, expandedSizeBytes=10, fileCount=1)
        WorkspaceSnapshotObject.objects.update(createdAt=self.old, updatedAt=self.old)
        self.manifest["roots"] = [{"objectRef": original_key}]
        report = self.collect()
        self.assertEqual(report.failures, [])
        self.assertEqual(report.cleaned, [])
        self.assertTrue((self.root / archive_key).exists())

        self.assertIn(archive_key, _api_roots(self.session, self.manifest, None))
        self.manifest["roots"] = []
        self.assertEqual(self.collect().cleaned, [])
        self.assertTrue((self.root / archive_key).exists())
        self.assertTrue((self.root / original_key).exists())

    def test_active_session_retains_every_generation_and_recovery_checkpoint(self):
        old = self.snapshot(generation=1, content=b"old generation")
        head = self.snapshot(generation=2, content=b"current head", current=True)
        selected = self.checkpoint(content=b"selected recovery")
        orphan = self.checkpoint(content=b"unselected historical recovery", checkpoint_id="checkpoint:old")
        # A legacy unknown baseline cannot have a committed head. Its media
        # can still contain bytes from an interrupted upload.
        unknown, run = self.create_owner()
        Session.objects.filter(pk=unknown.pk).update(workspaceBaselineKnown=False)
        unresolved = self.snapshot(session=unknown, run=run, content=b"uncommitted generation")
        for dry_run in (True, False):
            report = self.collect(dry_run=dry_run)
            self.assertEqual((report.cleaned, report.planned, report.failures), ([], [], []))
            for key in (old, head, selected, orphan, unresolved):
                self.assertTrue((self.root / key).exists())
        self.assertFalse(WorkspaceSnapshotObject.objects.filter(state="collected").exists())

    def test_frozen_run_baseline_survives_even_after_the_lease_is_released(self):
        frozen = self.snapshot(generation=1, content=b"frozen baseline", current=True)
        grant = create_agent_run_authorization(self.run, image_digest="sha256:" + "a"*64)
        head = self.snapshot(generation=2, content=b"new head", current=True)
        self.manifest["protectedAgentRunIds"] = [self.run.pk]
        self.assertEqual(_api_roots(self.session, self.manifest, None), {frozen, head})
        self.manifest["protectedAgentRunIds"] = []
        self.assertEqual(self.collect().cleaned, [])
        self.assertTrue((self.root / frozen).exists())
        self.assertTrue((self.root / head).exists())
        grant.refresh_from_db()
        self.assertEqual(grant.payload["sessionWorkspace"]["generation"], 1)

    def test_purged_owner_waits_for_staged_and_streaming_uploads_then_retires_metadata(self):
        self.session, self.run = self.create_owner(purged=True)
        key = self.snapshot()
        temp = key.rsplit("/", 1)[0] + "/.centaeris-immutable-abcdefgh.tmp"
        final = WorkspaceSnapshotObject.objects.create(
            keyDigest=key_digest(key), storageKey=key, session=self.session, kind="snapshot", registered=True,
        )
        temporary = WorkspaceSnapshotObject.objects.create(
            keyDigest=key_digest(temp), storageKey=temp, session=self.session, kind="temporary",
            state="collected", collectedAt=self.old, registered=True,
        )
        upload = WorkspaceSnapshotUpload.objects.create(
            id="d"*32, finalObject=final, temporaryObject=temporary, agent_run=self.run,
            jobId="finished", leaseOwner="lost", authorizationDigest="sha256:"+"0"*64,
            finalPublicationToken=final.publicationToken, temporaryPublicationToken=temporary.publicationToken,
        )
        for state in ("streaming", "staged"):
            WorkspaceSnapshotUpload.objects.filter(pk=upload.pk).update(state=state, updatedAt=self.old)
            for dry_run in (True, False):
                report = self.collect(dry_run=dry_run)
                self.assertEqual((report.cleaned, report.planned, report.failures), ([], [], []))
                self.assertIn(key, report.blocked)
                self.assertTrue((self.root / key).exists())
                self.assertTrue(WorkspaceSnapshotUpload.objects.filter(pk=upload.pk).exists())
        WorkspaceSnapshotUpload.objects.filter(pk=upload.pk).update(state="abandoned", updatedAt=self.old)
        self.assertIn(key, self.collect(dry_run=True).planned)
        self.assertTrue((self.root / key).exists())
        report = self.collect()
        self.assertEqual(report.failures, [])
        self.assertEqual(report.cleaned, [key])
        self.assertFalse((self.root / key).exists())
        self.assertFalse(WorkspaceSnapshotUpload.objects.filter(pk=upload.pk).exists())
        self.assertFalse(WorkspaceSnapshotObject.objects.filter(pk=temporary.pk).exists())
        self.assertEqual(self.collect().cleaned, [])
