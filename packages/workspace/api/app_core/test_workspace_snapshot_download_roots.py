"""A historical recovery root must be scoped and have an unchanged witness."""
from unittest.mock import patch

from django.test import TransactionTestCase

from .test_execution_publication_fencing import ExecutionPublicationFixture
from .workspace_snapshot_roots import WorkspaceRootsUnavailable, require_current_roots, validate_roots


class WorkspaceSnapshotDownloadRootTests(ExecutionPublicationFixture, TransactionTestCase):
    serialized_rollback = True

    def test_historical_checkpoint_cannot_be_claimed_by_another_owner(self):
        _, _, key = self._checkpoint_download_body()
        manifest = validate_roots(self.session, self.workspace_root_manifest)
        self.assertEqual(manifest["roots"][0]["objectRef"], key)
        manifest["roots"][0]["objectRef"] = key.replace(self.session.pk, "other")
        with self.assertRaisesMessage(WorkspaceRootsUnavailable, "workspace_snapshot_roots_invalid"):
            validate_roots(self.session, manifest)

    def test_changed_root_witness_cannot_open_a_recovery_object(self):
        self._checkpoint_download_body()
        manifest = validate_roots(self.session, self.workspace_root_manifest)
        with patch("app_core.workspace_snapshot_roots.current_witness", return_value=(2, "sha256:" + "b"*64)):
            with self.assertRaisesMessage(WorkspaceRootsUnavailable, "workspace_snapshot_roots_changed"):
                require_current_roots(self.session, manifest)
