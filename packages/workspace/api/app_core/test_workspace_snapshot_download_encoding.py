"""Downloads identify authoritative stored encoding without changing object bytes."""
import hashlib
import json
from pathlib import Path

from django.utils import timezone

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import connection
from django.test import TransactionTestCase

from . import test_execution_publication_fencing as fixtures
from .agent_run_authorization_factory import create_agent_run_authorization
from .models import AgentRun, Session, WorkspaceSnapshotMigration, WorkspaceSnapshotObject
from .tests import streaming_response_bytes
from .workspace_snapshot_publication import key_digest


class WorkspaceSnapshotDownloadEncodingTests(fixtures.ExecutionPublicationFixture,TransactionTestCase):
    serialized_rollback=True
    _checkpoint_download_body=fixtures.ExecutionPublicationFencingTests._checkpoint_download_body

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
        job=f"agent_run.lifecycle:{reader.pk}"
        owner="worker:encoding-download"
        with connection.cursor() as cursor:
            cursor.execute("INSERT INTO runtime.runtime_jobs(job_id,job_kind,status,lease_owner,lease_expires_at_ms,"
                "idempotency_key,session_id,payload_ref) VALUES(%s,'agent_run.lifecycle','running',%s,"
                "(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint+60000,%s,%s,%s)",
                [job,owner,f"{job}:{grant.digest}",self.session.pk,f"record:agent_run:{reader.pk}"])
        def delete_reader_job():
            with connection.cursor() as cursor:
                cursor.execute("DELETE FROM runtime.runtime_jobs WHERE job_id=%s",[job])
        self.addCleanup(delete_reader_job)
        response=self.client.post("/internal/agent-runs/session-workspace/download",data=json.dumps({
            "schema":"runtime.session_workspace.download.v1","jobId":job,"leaseOwner":owner,
            "agentRunId":reader.pk,"authorizationDigest":grant.digest}),content_type="application/json",
            HTTP_X_INTERNAL_TOKEN=settings.INTERNAL_API_TOKEN,
            HTTP_X_WORKSPACE_SNAPSHOT_ENCODING="tarZstdV1" if encoding=="frameV1" else "frameV1")
        received=streaming_response_bytes(response)
        self.assertEqual(response.status_code,200,received)
        self.assertEqual(response.get("X-Workspace-Snapshot-Encoding"),encoding)
        self.assertEqual(response["X-Content-Sha256"],sha)
        self.assertEqual(response["Content-Length"],str(len(snapshot)))
        self.assertEqual(received,snapshot)
        with default_storage.open(key,"rb") as stored:
            self.assertEqual(stored.read(),snapshot)
        self.session.refresh_from_db()
        self.assertEqual((self.session.workspaceGeneration,self.session.workspaceSnapshotEncoding,self.session.workspaceStorageKey),(1,encoding,key))

    def test_session_frame_header_matches_its_locked_stored_head(self):
        self.download_head("frameV1")

    def test_session_archive_header_preserves_original_compressed_identity(self):
        self.download_head("tarZstdV1")

    def test_execution_download_uses_its_immutable_archive_encoding(self):
        body,snapshot,_=self._checkpoint_download_body()
        response=self.client.post("/internal/agent-runs/execution-workspace/download",data=json.dumps(body),
            content_type="application/json",HTTP_X_INTERNAL_TOKEN=settings.INTERNAL_API_TOKEN,
            HTTP_X_WORKSPACE_SNAPSHOT_ENCODING="tarZstdV1")
        received=streaming_response_bytes(response)
        self.assertEqual(response.status_code,200,received)
        self.assertEqual(response.get("X-Workspace-Snapshot-Encoding"),"tarZstdV1")
        self.assertEqual(response["Content-Length"],str(len(snapshot)))
        self.assertEqual(response["X-Content-Sha256"],"sha256:"+hashlib.sha256(snapshot).hexdigest())
        self.assertEqual(received,snapshot)


    def test_execution_download_keeps_authorized_legacy_identity_and_streams_converted_archive(self):
        request, archive, archive_key = self._checkpoint_download_body()
        new = self.workspace_root_manifest["roots"][0]
        original_sha = "sha256:" + "1" * 64
        original_key = archive_key.rsplit("/", 1)[0] + "/" + original_sha[7:] + ".snapshot"
        source = WorkspaceSnapshotObject.objects.create(keyDigest=key_digest(original_key),
            storageKey=original_key, session=self.session, kind="snapshot", registered=True,
            snapshotEncoding="fileManifestV1", state="collected", collectedAt=timezone.now())
        mapping = WorkspaceSnapshotMigration.objects.create(source=source,
            archive=WorkspaceSnapshotObject.objects.get(storageKey=archive_key), sourceSizeBytes=300,
            archiveSizeBytes=len(archive), expandedSizeBytes=new["expandedSizeBytes"], fileCount=new["fileCount"])
        original = {"snapshotSha256": original_sha, "snapshotSizeBytes": mapping.sourceSizeBytes,
            "expandedSizeBytes": new["expandedSizeBytes"], "fileCount": new["fileCount"], "objectRef": original_key}
        with connection.cursor() as cursor:
            cursor.execute("SELECT payload_json FROM runtime.checkpoints WHERE checkpoint_id=%s",
                [request["checkpointId"]])
            checkpoint = json.loads(cursor.fetchone()[0])
            checkpoint["workspaceSnapshot"] = original
            cursor.execute("UPDATE runtime.checkpoints SET payload_json=%s WHERE checkpoint_id=%s",
                [json.dumps(checkpoint), request["checkpointId"]])
        new.update(original)

        def download():
            return self.client.post("/internal/agent-runs/execution-workspace/download", data=json.dumps(request),
                content_type="application/json", HTTP_X_INTERNAL_TOKEN=settings.INTERNAL_API_TOKEN)

        response = download()
        self.assertEqual(response.status_code, 200, getattr(response, 'content', None))
        self.assertEqual(response["X-Workspace-Snapshot-Encoding"], "tarZstdV1")
        self.assertEqual(response["X-Workspace-Snapshot-Original-Sha256"], original_sha)
        self.assertEqual(response["X-Workspace-Snapshot-Original-Size-Bytes"], "300")
        self.assertEqual(response["X-Content-Sha256"], "sha256:" + hashlib.sha256(archive).hexdigest())
        self.assertEqual(response["Content-Length"], str(len(archive)))
        self.assertEqual(streaming_response_bytes(response), archive)
        WorkspaceSnapshotMigration.objects.filter(pk=mapping.pk).update(fileCount=2)
        response = download()
        self.assertEqual(response.status_code, 503, response.content)
        self.assertEqual(response.json(), {"error": "execution_workspace_migration_unavailable"})
