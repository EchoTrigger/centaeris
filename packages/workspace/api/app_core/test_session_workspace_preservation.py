"""Historical receipts retain exact owner and payload through local garbage collection."""
from copy import deepcopy
from datetime import timedelta

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import TransactionTestCase
from django.utils import timezone

from .models import Session, SessionWorkspacePreservation
from .test_execution_publication_fencing import ExecutionPublicationFixture
from .test_workspace_snapshot_archive import sha
from .workspace_snapshot_gc import collect_workspace_snapshot_gc
from .workspace_snapshot_reachability_gc import _api_roots


class SessionWorkspacePreservationTests(ExecutionPublicationFixture, TransactionTestCase):
    serialized_rollback = True

    def test_preservation_receipt_survives_a_later_session_head_and_no_running_executor(self):
        original = deepcopy((self.authorization.payload, self.authorization.digest, self.authorization.signature))
        _, snapshot = self._body(b"stopped workspace")
        key = (f"workspaces/{self.workspace.pk}/sessions/{self.session.pk}/"
               f"snapshots/1/{sha(snapshot)[7:]}.snapshot")
        self.assertEqual(default_storage.save(key, ContentFile(snapshot)), key)
        environment = self.run.environment
        descriptor = {"generation": 1, "snapshotSha256": sha(snapshot), "snapshotSizeBytes": len(snapshot),
                      "expandedSizeBytes": len(b"stopped workspace"), "fileCount": 1}
        receipt = SessionWorkspacePreservation.objects.create(
            id="sha256:" + "c"*64, session=self.session, agent_run=self.run, origin_agent_run=self.run,
            environment=environment, authorization_digest=self.authorization.digest,
            origin_authorization_digest=self.authorization.digest, allocation_execution_id="original",
            instance_id="instance_" + "d"*64, container_id="e"*64, profile_digest=environment.environment_profile_digest,
            baseline=self.authorization.payload["sessionWorkspace"], workspace=descriptor,
            snapshot_encoding="tarZstdV1", storage_key=key, creator_lease_digest="sha256:" + "f"*64,
            creator_controller_epoch=1,
        )
        Session.objects.filter(pk=self.session.pk).update(workspaceGeneration=2, workspaceLastAdvancedAgentRun=self.run)
        self.session.refresh_from_db()
        self._lease(self.owner, expired=True)
        self.assertIn(key, _api_roots(self.session, {"roots": [], "protectedAgentRunIds": []}, None))
        report = collect_workspace_snapshot_gc(timezone.now() + timedelta(days=2), False)
        self.assertEqual((report.cleaned, report.failures), ([], []))
        with default_storage.open(key, "rb") as stored:
            self.assertEqual(stored.read(), snapshot)
        receipt.refresh_from_db()
        self.assertEqual((receipt.agent_run_id, receipt.origin_agent_run_id, receipt.environment_id),
                         (self.run.pk, self.run.pk, self.run.environment_id))
        self.assertEqual((receipt.workspace, receipt.snapshot_encoding, receipt.storage_key),
                         (descriptor, "tarZstdV1", key))
        self.assertEqual(receipt.baseline, original[0]["sessionWorkspace"])
        with self.assertRaisesMessage(ValueError, "session_workspace_preservation_immutable"):
            receipt.save()
        self.authorization.refresh_from_db()
        self.assertEqual((self.authorization.payload, self.authorization.digest, self.authorization.signature), original)
        self.session.refresh_from_db()
        self.assertEqual(self.session.workspaceGeneration, 2)
