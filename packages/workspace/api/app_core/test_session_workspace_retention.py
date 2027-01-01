"""Committed Session workspace authority survives idle time and later admission."""
from copy import deepcopy
from datetime import timedelta
import os

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import TransactionTestCase
from django.utils import timezone

from . import test_workspace_web_admission as fixtures
from .models import AgentRun, Session, SessionAssetLink, SessionEvent, WorkspaceMembership
from .test_hosted_operations import OperationFixture
from .workspace_snapshot_gc import collect_workspace_snapshot_gc
from .test_workspace_snapshot_archive import compress, manifest_for, sha, tar_bytes


class SessionWorkspaceRetentionTests(OperationFixture, TransactionTestCase):
    serialized_rollback = True
    old_run = fixtures.WorkspaceWebAdmissionTests.old_run
    seal = fixtures.WorkspaceWebAdmissionTests.seal

    def test_month_old_committed_workspace_and_session_facts_survive_gc_and_continuation(self):
        run = self.old_run()
        session = run.session
        original_grant = deepcopy((run.authorization.payload, run.authorization.digest, run.authorization.signature))
        content = b"authoritative committed workspace"
        snapshot = compress(tar_bytes(manifest_for(content, "notes.txt"), [content]))
        key = f"workspaces/{run.workspace_id}/sessions/{session.pk}/snapshots/1/{sha(snapshot)[7:]}.snapshot"
        self.assertEqual(default_storage.save(key, ContentFile(snapshot)), key)
        Session.objects.filter(pk=session.pk).update(
            workspaceGeneration=1, workspaceStorageKey=key, workspaceSnapshotSha256=sha(snapshot),
            workspaceSnapshotEncoding="tarZstdV1", workspaceSnapshotSizeBytes=len(snapshot),
            workspaceExpandedSizeBytes=len(content), workspaceFileCount=1, workspaceLastAdvancedAgentRun=run,
        )
        self.seal(run, "stored answer")
        session.refresh_from_db()
        baseline = {name: getattr(session, name) for name in (
            "workspaceGeneration", "workspaceStorageKey", "workspaceSnapshotSha256",
            "workspaceSnapshotSizeBytes", "workspaceExpandedSizeBytes", "workspaceFileCount",
            "workspaceLastAdvancedAgentRun_id", "current_environment_id",
        )}
        old = timezone.now() - timedelta(days=35)
        Session.objects.filter(pk=session.pk).update(createdAt=old, updatedAt=old)
        AgentRun.objects.filter(pk=run.pk).update(status="completed", completedAt=old)
        os.utime(default_storage.path(key), (old.timestamp(), old.timestamp()))
        facts = (list(SessionEvent.objects.filter(session=session).values()),
                 list(SessionAssetLink.objects.filter(session=session).values()),
                 list(WorkspaceMembership.objects.filter(workspace=self.workspace).values()))

        report = collect_workspace_snapshot_gc(timezone.now() - timedelta(days=1), False)
        self.assertEqual((report.planned, report.cleaned, report.blocked, report.failures), ([], [], [], []))
        with default_storage.open(session.workspaceStorageKey, "rb") as stored:
            self.assertEqual(stored.read(), snapshot)
        second = self.post(self.create_url + f"/{session.pk}/messages", operationId="month-later")
        self.assertEqual(second.status_code, 202, second.content)
        continued = AgentRun.objects.get(pk=second.json()["agentRunId"])
        self.assertEqual(continued.session_id, session.pk)
        self.assertTrue(session.workspaceBaselineKnown)
        self.assertEqual(continued.authorization.payload["sessionWorkspace"], {
            "generation": 1, "snapshotSha256": sha(snapshot),
            "snapshotSizeBytes": len(snapshot), "expandedSizeBytes": len(content), "fileCount": 1,
        })
        run.authorization.refresh_from_db()
        self.assertEqual((run.authorization.payload, run.authorization.digest, run.authorization.signature), original_grant)
        session.refresh_from_db()
        self.assertEqual({name: getattr(session, name) for name in baseline}, baseline)
        self.assertEqual((list(SessionEvent.objects.filter(session=session).values()),
                          list(SessionAssetLink.objects.filter(session=session).values()),
                          list(WorkspaceMembership.objects.filter(workspace=self.workspace).values())), facts)
