"""Historical publication rows and archived upload verification without an executor."""

import hashlib
import io
import json
from pathlib import Path
import tempfile

from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import connection
from django.test import TransactionTestCase, override_settings

from .agent_run_authorization_factory import create_agent_run_authorization
from .models import AgentRun, ModelConfig, Workspace
from .testing import create_session
from .test_workspace_snapshot_archive import compress, manifest_for, tar_bytes
from .workspace_snapshot import SnapshotValidationError
from .workspace_snapshot_publication import SessionWorkspaceError, validate_archived_upload


class ExecutionPublicationFixture:
    def setUp(self):
        super().setUp()
        storage = tempfile.TemporaryDirectory(prefix="execution-publication-")
        self.storage_root = Path(storage.name)
        self.addCleanup(storage.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=storage.name))
        user = User.objects.create_user(username="publication-owner")
        workspace = Workspace.objects.create(name="Publication fencing", createdBy=user)
        workspace.members.add(user)
        model = ModelConfig.objects.create(id="publication-model", displayName="Publication")
        self.user, self.workspace, self.model = user, workspace, model
        self.session = create_session(workspace=workspace, owner=user)
        self.run = AgentRun.objects.create(
            workspace=workspace, session=self.session, user=user,
            modelConfig=model, prompt="persist files", status="running",
        )
        self.authorization = create_agent_run_authorization(
            self.run, image_digest="sha256:" + "a" * 64,
        )
        self.job_id = f"agent_run.lifecycle:{self.run.id}"
        self.owner = "worker:publication-first"
        self.replacement = "worker:publication-replacement"
        with connection.cursor() as cursor:
            # The API test database has no Runtime migrations. Match the lease
            # fields read by this API, as in the existing internal CAS fixture.
            cursor.execute("CREATE SCHEMA IF NOT EXISTS runtime")
            cursor.execute(
                "CREATE TABLE IF NOT EXISTS runtime.runtime_jobs("
                "job_id text PRIMARY KEY, job_kind text NOT NULL, status text NOT NULL, lease_purpose text NOT NULL DEFAULT 'execute', "
                "lease_owner text, lease_expires_at_ms bigint, idempotency_key text NOT NULL, "
                "session_id text, payload_ref text)"
            )
            cursor.execute(
                "INSERT INTO runtime.runtime_jobs(job_id,job_kind,status,lease_owner,"
                "lease_expires_at_ms,idempotency_key,session_id,payload_ref) "
                "VALUES(%s,'agent_run.lifecycle','running',%s,"
                "(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint+60000,%s,%s,%s)",
                [self.job_id, self.owner, f"{self.job_id}:{self.authorization.digest}",
                 self.session.id, f"record:agent_run:{self.run.id}"],
            )
            cursor.execute("SELECT pg_backend_pid()")
            self.main_connection_pid = cursor.fetchone()[0]
        self.addCleanup(self._delete_job)

    def _delete_job(self):
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM runtime.runtime_jobs WHERE job_id=%s", [self.job_id])

    def _lease(self, owner, *, expired=False):
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE runtime.runtime_jobs SET lease_owner=%s, lease_expires_at_ms="
                "(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint+%s WHERE job_id=%s",
                [owner, -1 if expired else 60000, self.job_id],
            )

    def _body(self, content=b"AAA", *, owner=None):
        manifest = manifest_for(content, "notes.txt")
        snapshot = compress(tar_bytes(manifest, [content]))
        metadata = json.dumps({
            "schema": "runtime.session_workspace.commit.v2",
            "snapshotEncoding": "tarZstdV1",
            "jobId": self.job_id, "leaseOwner": owner or self.owner,
            "agentRunId": self.run.id, "authorizationDigest": self.authorization.digest,
            "snapshotSha256": "sha256:" + hashlib.sha256(snapshot).hexdigest(),
            "snapshotSizeBytes": len(snapshot), "expandedSizeBytes": len(content),
            "fileCount": 1,
        }, separators=(",", ":")).encode()
        return len(metadata).to_bytes(4, "big") + metadata + snapshot, snapshot

    def _assert_snapshot(self, expected):
        self.session.refresh_from_db()
        self.assertEqual(self.session.workspaceGeneration, 1)
        self.assertEqual(self.session.workspaceLastAdvancedAgentRun_id, self.run.id)
        self.assertTrue(default_storage.exists(self.session.workspaceStorageKey))
        with default_storage.open(self.session.workspaceStorageKey, "rb") as stored:
            self.assertEqual(stored.read(), expected)


    def _checkpoint_download_body(self):
        body, snapshot = self._body()
        metadata = validate_archived_upload(io.BytesIO(body), len(body), self.run)
        checkpoint_id = "checkpoint:download-purge-race"
        metadata.update(schema="runtime.execution_workspace.stage.v2", checkpointId=checkpoint_id)
        encoded = json.dumps(metadata, separators=(",", ":")).encode()
        archive = len(encoded).to_bytes(4, "big") + encoded + snapshot
        validate_archived_upload(io.BytesIO(archive), len(archive), self.run)
        digest = hashlib.sha256(checkpoint_id.encode()).hexdigest()
        key = (f"workspaces/{self.workspace.pk}/sessions/{self.session.pk}/agent-runs/{self.run.pk}/"
               f"execution-checkpoints/{digest}/{metadata['snapshotSha256'][7:]}.snapshot")
        self.assertEqual(default_storage.save(key, ContentFile(snapshot)), key)
        stored_snapshot = {"objectRef": key, **{name: metadata[name] for name in (
            "snapshotSha256", "snapshotSizeBytes", "expandedSizeBytes", "fileCount",
        )}}
        checkpoint = {
            "schema": "runtime.recovery_checkpoint.v1", "checkpointId": checkpoint_id,
            "sessionId": self.session.id, "agentRunId": self.run.id,
            "executionId": "execution:download-purge-race",
            "authorizationDigest": self.authorization.digest, "sessionSequence": 1,
            "modelRequestId": "request:download-purge-race",
            "workspaceSnapshot": stored_snapshot, "createdAtMs": 1,
        }
        with connection.cursor() as cursor:
            cursor.execute(
                "CREATE TABLE IF NOT EXISTS runtime.checkpoints("
                "checkpoint_id text PRIMARY KEY, kind text NOT NULL, "
                "session_id text NOT NULL, turn_id text NOT NULL, status text NOT NULL, "
                "done_reason text, updated_at_ms bigint NOT NULL, payload_json text NOT NULL)"
            )
            cursor.execute(
                "INSERT INTO runtime.checkpoints("
                "checkpoint_id,kind,session_id,turn_id,status,done_reason,updated_at_ms,payload_json) "
                "VALUES(%s,'recovery',%s,%s,'committed',NULL,1,%s)",
                [checkpoint_id, self.session.id, self.run.turn_id,
                 json.dumps(checkpoint, separators=(",", ":"))],
            )

        def delete_checkpoint():
            with connection.cursor() as cursor:
                cursor.execute("DELETE FROM runtime.checkpoints WHERE checkpoint_id=%s", [checkpoint_id])

        self.addCleanup(delete_checkpoint)
        self.workspace_root_manifest = {
            "schema": "runtime.workspace_snapshot.roots.v1", "sessionId": self.session.pk,
            "sessionSequence": 1, "authorityFingerprint": "sha256:" + "a" * 64,
            "protectedAgentRunIds": [self.run.pk], "roots": [{
                "checkpointId": checkpoint_id, "agentRunId": self.run.pk,
                "authorizationDigest": self.authorization.digest, **stored_snapshot,
            }],
        }
        return metadata, snapshot, key


class ExecutionPublicationFencingTests(ExecutionPublicationFixture, TransactionTestCase):
    serialized_rollback = True

    def test_verified_archived_bytes_do_not_change_a_session_even_after_lease_replacement(self):
        archive, _ = self._body()
        self._lease(self.replacement)
        body = validate_archived_upload(io.BytesIO(archive), len(archive), self.run)
        self.assertEqual(body["leaseOwner"], self.owner)
        self._lease(self.replacement, expired=True)
        self.assertEqual(validate_archived_upload(io.BytesIO(archive), len(archive), self.run), body)
        self.session.refresh_from_db()
        self.assertEqual((self.session.workspaceGeneration, self.session.workspaceStorageKey), (0, ""))

    def test_corrupt_incomplete_and_trailing_payloads_are_rejected_before_reuse(self):
        archive, _ = self._body()
        for bad in (archive[:2], archive[:-1], archive + b"x", archive[:-1] + bytes([archive[-1] ^ 1])):
            with self.subTest(length=len(bad)):
                with self.assertRaises((SnapshotValidationError, SessionWorkspaceError)):
                    validate_archived_upload(io.BytesIO(bad), len(archive), self.run)
        self.assertFalse(list(self.storage_root.rglob("*.snapshot")))
        validate_archived_upload(io.BytesIO(archive), len(archive), self.run)

    def test_upload_identity_shape_encoding_and_declared_length_are_checked(self):
        archive, snapshot = self._body()
        body = validate_archived_upload(io.BytesIO(archive), len(archive), self.run)
        for changes in (
            {"jobId": "wrong"}, {"agentRunId": "another"}, {"schema": "unknown"},
            {"authorizationDigest": "sha256:" + "e" * 64}, {"leaseOwner": "short"},
            {"leaseOwner": self.owner + "\n"}, {"extra": 1}, {"snapshotEncoding": "frameV1"},
            {"fileCount": 2**31}, {"expandedSizeBytes": -1}, {"snapshotSizeBytes": len(snapshot) + 1},
        ):
            with self.subTest(changes=changes):
                header = json.dumps(body | changes).encode()
                data = len(header).to_bytes(4, "big") + header + snapshot
                with self.assertRaises(SessionWorkspaceError):
                    validate_archived_upload(io.BytesIO(data), len(data), self.run)
        for length in (len(archive) - 1, len(archive) + 1):
            with self.assertRaises(SessionWorkspaceError):
                validate_archived_upload(io.BytesIO(archive), length, self.run)

    def test_interrupted_source_fails_without_publishing_partial_bytes(self):
        class Interrupted(io.BytesIO):
            def read(self, count):
                if self.tell() > 4:
                    raise OSError("interrupted")
                return super().read(min(4, count))

        archive, _ = self._body()
        with self.assertRaisesMessage(OSError, "interrupted"):
            validate_archived_upload(Interrupted(archive), len(archive), self.run)
        self._checkpoint_download_body()
        self.session.refresh_from_db()
        self.assertEqual(self.session.workspaceGeneration, 0)
