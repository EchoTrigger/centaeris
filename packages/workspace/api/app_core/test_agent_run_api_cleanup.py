from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import hashlib
import json
import tempfile
from threading import get_ident
import time
from io import BytesIO
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError
import uuid

from botocore.exceptions import ClientError, ReadTimeoutError
from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import connection, connections, IntegrityError, transaction
from django.test import RequestFactory, TransactionTestCase, override_settings
from django.utils import timezone

from . import models
from .artifact_publish import ArtifactPublishError, publish_artifact
from .artifact_storage import ARTIFACT_WRITE_METADATA_KEY, ArtifactLocator, ArtifactObjectMissing
from .artifact_storage_test_fixtures import ARTIFACT_TEST_BUCKET, install_artifact_client
from .http.agent_run_api import CreateRunRequest
from .agent_run_api_cleanup import collect_agent_run_api_cleanup
from .agent_run_api_credentials import create_credential
from .agent_run_api_runs import accept_run
from .model_quota_dispatch import settle_model_attempt
from .model_quota_retention import collect_due_quota_receipts
from .model_usage import model_attempt


class AgentRunApiCleanupTests(TransactionTestCase):
    serialized_rollback = True
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="agent-run-api-cleanup-")
        self.addCleanup(self.directory.cleanup)
        settings = override_settings(MEDIA_ROOT=self.directory.name)
        settings.enable()
        self.addCleanup(settings.disable)
        user = User.objects.create_user(username="agent-run-api-cleanup-owner")
        workspace = models.Workspace.objects.create(name="API", createdBy=user)
        models.WorkspaceMembership.objects.create(workspace=workspace, user=user, role="owner")
        model = models.ModelConfig.objects.create(displayName="Model")
        self.credential, _ = create_credential(user, workspace.pk, model.pk, name="Backend")
        self.operation, self.run = self.accept()
        self.runtime = patch("app_core.agent_run_api_cleanup._purge_runtime", side_effect=self.purge_runtime).start()
        self.addCleanup(patch.stopall)
        self.redis = patch("app_core.agent_run_api_cleanup.redis.Redis.from_url").start()

    def accept(self):
        with patch("app_core.agent_run_api_runs.request_execution_profile", return_value={
            "schema": "runtime.execution_profile.v1", "imageDigest": "sha256:" + "a" * 64,
        }), patch("app_core.agent_run_api_runs.schedule_agent_run_lifecycle", return_value="inserted"):
            return accept_run(self.credential, f"{int(time.time())}.{uuid.uuid4()}",
                CreateRunRequest(prompt="private input"))

    def purge_runtime(self, run):
        self.assertFalse(connection.in_atomic_block, "Runtime must acquire the same Session on its own connection")

    def publish(self, name, content, call="publish-1", *, run=None):
        run = run if run is not None else self.run
        digest = "sha256:" + hashlib.sha256(content).hexdigest()
        identity = "pub_" + hashlib.sha256(json.dumps([run.pk, call], separators=(",", ":")).encode()).hexdigest()
        body = {"schema": "artifact.publication.v1", "publicationId": identity,
            "agentRunId": run.pk, "authorizationDigest": run.authorization.digest,
            "toolCallId": call, "filename": name, "sizeBytes": len(content), "sha256": digest}
        metadata = json.dumps(body, separators=(",", ":")).encode()
        request = RequestFactory().post("/internal/artifacts/publish",
            len(metadata).to_bytes(4, "big") + metadata + content, content_type="application/octet-stream")
        return publish_artifact(request)[1]

    def settle(self, *, no_allocation=False, accepted_run=None):
        operation, run = accepted_run if accepted_run is not None else (self.operation, self.run)
        now = timezone.now()
        models.AgentRun.objects.filter(pk=run.pk).update(
            status="cancelled" if no_allocation else "completed", completedAt=now,
            transitionReason="agent_run_cancelled" if no_allocation else "agent_run_completed",
            preAdmissionCancelledAt=now if no_allocation else None,
        )
        operation.deliveryClosedAt = now
        operation.save(update_fields=["deliveryClosedAt"])
        if not no_allocation:
            models.SessionEnvironment.objects.filter(pk=run.environment_id).update(
                controller_epoch=1, controller_run=run, controller_lease_owner="fixture-cleanup",
                controller_released=True, controller_purpose="cleanup",
            )
            models.AgentRunEnvironmentRelease.objects.create(agent_run=run, environment=run.environment,
                authorization_digest=run.authorization.digest, controller_epoch=1,
                controller_lease_digest="sha256:" + hashlib.sha256(
                    b"workspace:environment-controller-lease:v1\0fixture-cleanup").hexdigest())

    def test_payload_and_unregistered_temp_cleanup_preserves_only_receipt_and_shared_bytes(self):
        install_artifact_client(self)
        private = self.publish("private.docx", b"private bytes")
        shared = self.publish("shared.docx", b"shared bytes", "publish-2")
        self.assertFalse(models.UserLibraryObject.objects.exists())
        # The same key string in the local Library names a separate object.
        default_storage.save(shared.storageKey, ContentFile(b"shared bytes"))
        library = models.UserLibraryObject.objects.create(owner=self.run.user, displayName="Saved",
            objectKind="file", contentType=shared.contentType, sizeBytes=shared.sizeBytes,
            sha256=shared.sha256, storageKey=shared.storageKey, status="ready", contentGeneration=1)
        prefix = f"workspaces/{self.run.workspace_id}/sessions/{self.run.session_id}"
        orphan = default_storage.save(f"{prefix}/snapshots/1/.centaeris-immutable-abcd1234.tmp", ContentFile(b"partial"))
        self.settle()
        report = collect_agent_run_api_cleanup()
        self.assertEqual(report.failures, [])
        self.assertEqual(report.cleaned, [self.run.pk])
        self.assertFalse(models.Session.objects.filter(pk=self.run.session_id).exists())
        self.assertFalse(models.AgentRun.objects.filter(pk=self.run.pk).exists())
        self.assertFalse(models.AgentRunAuthorization.objects.filter(agent_run_id=self.run.pk).exists())
        for artifact in (private, shared):
            with self.assertRaises(ArtifactObjectMissing):
                ArtifactLocator.from_artifact(artifact).open(artifact.sizeBytes)
        self.assertFalse(default_storage.exists(orphan))
        with default_storage.open(shared.storageKey, "rb") as source:
            self.assertEqual(source.read(), b"shared bytes")
        self.assertTrue(models.UserLibraryObject.objects.filter(pk=library.pk).exists())
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.cleanupStatus, "completed")
        self.assertEqual(collect_agent_run_api_cleanup().cleaned, [])
        self.runtime.assert_called_once()
        expected = f"workspace-agent:agent-run:{{{self.run.pk}}}"
        self.redis.return_value.delete.assert_called_once_with(f"{expected}:signals", f"{expected}:live:text", f"{expected}:live:meta", f"{expected}:live:reasoning")

    def test_quota_usage_survives_api_purge_without_diagnostics(self):
        quota = models.ModelQuota.objects.create(
            workspace_id=self.run.workspace_id, scope="member", user_id=self.run.user_id,
            limit=200_000, windowKind="rolling", durationSeconds=18_000,
        )
        attempt = model_attempt(self.run)
        now = attempt.admitted_at
        logs = models.ModelRunLog.objects
        base = {"agentRunId": self.run.pk, "modelConfig_id": self.run.modelConfig_id}
        logs.create(**base, status="success", error="legacy")
        admission = dict(base, workspaceId=self.run.workspace_id, userId=self.run.user_id, admittedAt=now)
        logs.create(**admission, status="not_sent")
        pending = logs.create(
            **admission, id=attempt.id, status="pending", estimatedTokens=15_000, quotaCleanupAt=now,
            requestFingerprint="c" * 64,
        )
        self.assertEqual(collect_due_quota_receipts(), 0)
        pending.refresh_from_db()
        self.assertEqual(pending.quotaCleanupAt, now)
        failed = logs.create(
            **admission, status="error", error="provider detail", totalTokens=8_000,
            requestFingerprint="a" * 64, receiptDigest="b" * 64,
        )
        self.settle()
        self.assertEqual(collect_agent_run_api_cleanup().cleaned, [self.run.pk])
        self.assertFalse(models.AgentRun.objects.filter(pk=self.run.pk).exists())
        self.assertCountEqual(logs.values_list("pk", flat=True), [pending.pk, failed.pk])
        pending.refresh_from_db()
        failed.refresh_from_db()
        self.assertEqual((pending.estimatedTokens, failed.totalTokens), (15_000, 8_000))
        self.assertEqual(failed.receiptDigest, "b" * 64)
        for fact in (pending, failed):
            self.assertEqual((fact.error, fact.requestFingerprint), ("", None))
            self.assertEqual(fact.quotaCleanupAt, now + timedelta(seconds=quota.durationSeconds))

        for _ in range(2):
            settle_model_attempt(
                attempt, status="error", usage={"total_tokens": 12_345}, error="provider_unavailable",
            )
        pending.refresh_from_db()
        self.assertEqual(pending.totalTokens, 12_345)
        self.assertEqual((pending.error, pending.requestFingerprint), ("", None))
        self.assertEqual(pending.quotaCleanupAt, now + timedelta(seconds=quota.durationSeconds))
        self.assertEqual(logs.count(), 2)

    def test_deleted_credential_leaves_no_receipt_after_cleanup(self):
        self.operation.credential.delete()
        self.operation.refresh_from_db()
        self.settle(no_allocation=True)
        self.assertEqual(collect_agent_run_api_cleanup().cleaned, [self.run.pk])
        self.assertFalse(models.AgentRunApiOperation.objects.filter(pk=self.operation.pk).exists())

    def test_open_delivery_blocks_and_expired_delivery_reclaims_cancelled_no_allocation(self):
        self.settle(no_allocation=True)
        self.operation.deliveryClosedAt = None
        self.operation.save(update_fields=["deliveryClosedAt"])
        self.assertEqual(collect_agent_run_api_cleanup().cleaned, [])
        self.runtime.assert_not_called()
        models.AgentRunApiOperation.objects.filter(pk=self.operation.pk).update(deliveryLeaseUntil=timezone.now() - timedelta(seconds=1))
        report = collect_agent_run_api_cleanup()
        self.assertEqual(report.failures, [])
        self.assertEqual(report.cleaned, [self.run.pk])
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.reasonCode, "agent_run_cancelled")
        self.assertFalse(models.AgentRunEnvironmentRelease.objects.exists())

    def test_failed_storage_delete_retains_owner_for_retry(self):
        client = install_artifact_client(self)
        artifact = self.publish("result.docx", b"bytes")
        locator = ArtifactLocator.from_artifact(artifact)
        self.settle()
        now = timezone.now()
        with patch("django.utils.timezone.now", return_value=now):
            with patch.object(client, "delete_object", side_effect=OSError("unavailable")) as delete:
                self.assertEqual(collect_agent_run_api_cleanup().failures, [self.run.pk])
                delete.assert_called_once_with(Bucket=ARTIFACT_TEST_BUCKET, Key=locator.key, VersionId=locator.version_id)
            self.assertEqual(collect_agent_run_api_cleanup().cleaned, [])
        self.assertTrue(models.Session.objects.filter(pk=self.run.session_id).exists())
        with locator.open(artifact.sizeBytes) as stored:
            self.assertEqual(stored.read(), b"bytes")
        with patch("django.utils.timezone.now", return_value=now + timedelta(seconds=60)):
            self.assertEqual(collect_agent_run_api_cleanup().cleaned, [self.run.pk])
        with self.assertRaises(ArtifactObjectMissing):
            locator.open(artifact.sizeBytes)

    def test_bounded_cleanup_advances_past_runtime_refusal_and_storage_failure(self):
        client = install_artifact_client(self)
        second = self.accept()
        third = self.accept()
        artifact = self.publish("result.docx", b"bytes", run=second[1])
        locator = ArtifactLocator.from_artifact(artifact)
        self.settle(no_allocation=True)
        self.settle(accepted_run=second)
        self.settle(accepted_run=third, no_allocation=True)
        first_id, second_id, third_id = self.run.pk, second[1].pk, third[1].pk
        now = timezone.now()

        def runtime_refuses_first(run):
            self.purge_runtime(run)
            if run.pk == first_id:
                raise HTTPError("/internal/agent-runs/api-run-purge", 409, "conflict", None, None)

        self.runtime.side_effect = runtime_refuses_first
        with (
            patch("django.utils.timezone.now", return_value=now),
            patch.object(client, "delete_object", side_effect=OSError("unavailable")),
        ):
            self.assertEqual(collect_agent_run_api_cleanup(dry_run=True).planned, [first_id, second_id, third_id])
            self.runtime.assert_not_called()
            self.assertEqual(collect_agent_run_api_cleanup(limit=1).blocked, [first_id])
            self.assertEqual(collect_agent_run_api_cleanup(limit=1).failures, [second_id])
            self.assertEqual(collect_agent_run_api_cleanup(limit=1).cleaned, [third_id])
            self.assertEqual(collect_agent_run_api_cleanup(dry_run=True).planned, [])
        with locator.open(artifact.sizeBytes) as stored:
            self.assertEqual(stored.read(), b"bytes")

        self.runtime.side_effect = self.purge_runtime
        with patch("django.utils.timezone.now", return_value=now + timedelta(seconds=60)):
            self.assertEqual(collect_agent_run_api_cleanup(limit=1).cleaned, [first_id])
            self.assertEqual(collect_agent_run_api_cleanup(limit=1).cleaned, [second_id])
        with self.assertRaises(ArtifactObjectMissing):
            locator.open(artifact.sizeBytes)
        self.assertEqual(
            [attempt.args[0].pk for attempt in self.runtime.call_args_list],
            [first_id, second_id, third_id, first_id, second_id],
        )

    def test_concurrent_collector_does_not_purge_a_reserved_run(self):
        self.settle(no_allocation=True)
        primary_thread = get_ident()
        concurrent_reports = []

        def collect_on_second_connection():
            try:
                return collect_agent_run_api_cleanup(limit=1)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as executor:
            def purge_runtime(run):
                self.purge_runtime(run)
                if get_ident() == primary_thread:
                    concurrent_reports.append(executor.submit(collect_on_second_connection).result(timeout=10))

            self.runtime.side_effect = purge_runtime
            report = collect_agent_run_api_cleanup(limit=1)

        self.assertEqual(len(concurrent_reports), 1)
        concurrent = concurrent_reports[0]
        self.assertEqual((concurrent.cleaned, concurrent.blocked, concurrent.failures), ([], [], []))
        self.assertEqual(report.cleaned, [self.run.pk])
        self.runtime.assert_called_once()

    def test_dry_run_reports_failure_without_updating_operation(self):
        self.settle(no_allocation=True)
        with patch("app_core.agent_run_api_cleanup._session_ready", side_effect=OSError("unavailable")):
            self.assertEqual(collect_agent_run_api_cleanup(dry_run=True).failures, [self.run.pk])
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.cleanupStatus, "pending")
        self.runtime.assert_not_called()

    def test_cleanup_waits_for_late_put_and_erases_its_exact_version(self):
        client = install_artifact_client(self, Mock())
        client.head_object.side_effect = ClientError({
            "Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404},
        }, "HeadObject")

        def late_put(**fields):
            row = models.Artifact.objects.get(agent_run=self.run)
            self.assertTrue(row.storageWriteStarted)
            self.assertFalse(connection.in_atomic_block)
            self.settle()
            report = collect_agent_run_api_cleanup()
            self.assertEqual(report.blocked, [self.run.pk])
            self.assertTrue(models.Artifact.objects.filter(pk=row.pk).exists())
            client.delete_object.assert_not_called()
            return {"VersionId": "late-version"}

        client.put_object.side_effect = late_put
        client.get_object.return_value = {
            "Body": BytesIO(b"bytes"), "ContentLength": 5, "VersionId": "late-version",
        }
        now = timezone.now()
        with patch("django.utils.timezone.now", return_value=now):
            with self.assertRaisesRegex(ArtifactPublishError, "artifact_run_terminal"):
                self.publish("late.bin", b"bytes")
        row = models.Artifact.objects.get(agent_run=self.run)
        self.assertEqual((row.status, row.storageVersionId), ("staging", "late-version"))
        with patch("django.utils.timezone.now", return_value=now + timedelta(seconds=60)):
            self.assertEqual(collect_agent_run_api_cleanup().cleaned, [self.run.pk])
        client.delete_object.assert_called_once_with(Bucket=ARTIFACT_TEST_BUCKET, Key=row.storageKey, VersionId="late-version")
        self.assertFalse(models.Artifact.objects.filter(pk=row.pk).exists())

    def test_cleanup_commit_failure_keeps_reconciled_locator_after_exact_delete(self):
        client = install_artifact_client(self, Mock())
        client.put_object.side_effect = ReadTimeoutError(endpoint_url="http://rustfs")
        with self.assertRaisesRegex(ArtifactPublishError, "artifact_storage_unavailable"):
            self.publish("unknown.bin", b"bytes")
        row = models.Artifact.objects.get(agent_run=self.run)
        self.assertTrue(row.storageWriteStarted)
        self.assertIsNone(row.storageVersionId)
        self.settle()
        client.head_object.return_value = {
            "VersionId": "reconciled", "Metadata": {ARTIFACT_WRITE_METADATA_KEY: row.pk},
        }
        client.get_object.return_value = {
            "Body": BytesIO(b"bytes"), "ContentLength": 5, "VersionId": "reconciled",
        }
        now = timezone.now()
        self.redis.return_value.delete.side_effect = OSError("failure after exact delete")
        with patch("django.utils.timezone.now", return_value=now):
            self.assertEqual(collect_agent_run_api_cleanup().failures, [self.run.pk])
        row.refresh_from_db()
        self.assertEqual(row.storageVersionId, "reconciled")
        self.redis.return_value.delete.side_effect = None
        with patch("django.utils.timezone.now", return_value=now + timedelta(seconds=60)):
            self.assertEqual(collect_agent_run_api_cleanup().cleaned, [self.run.pk])
        client.head_object.assert_called_once()
        self.assertEqual(client.delete_object.call_args_list, [
            call(Bucket=ARTIFACT_TEST_BUCKET, Key=row.storageKey, VersionId="reconciled"),
            call(Bucket=ARTIFACT_TEST_BUCKET, Key=row.storageKey, VersionId="reconciled"),
        ])

    def test_interactive_environment_and_release_remain_immutable(self):
        self.settle()
        models.Session.objects.filter(pk=self.run.session_id).update(purpose="interactive")
        models.AgentRunApiOperation.objects.filter(pk=self.operation.pk).update(cleanupStatus="cleaning")
        for model, key, reason in (
            (models.SessionEnvironment, self.run.environment_id, "environment_profile_binding_immutable"),
            (models.AgentRunEnvironmentRelease, models.AgentRunEnvironmentRelease.objects.get(agent_run=self.run).pk,
             "environment_release_immutable"),
        ):
            with self.subTest(model=model.__name__), self.assertRaisesRegex(IntegrityError, reason), transaction.atomic():
                model.objects.filter(pk=key)._raw_delete(connection.alias)

    def test_receipt_expiry_after_cleanup_does_not_restore_execution_identity(self):
        self.settle(no_allocation=True)
        self.assertEqual(collect_agent_run_api_cleanup().cleaned, [self.run.pk])
        models.AgentRunApiOperation.objects.filter(pk=self.operation.pk).update(expiresAt=timezone.now() - timedelta(seconds=1))
        collect_agent_run_api_cleanup()
        self.assertFalse(models.AgentRunApiOperation.objects.filter(pk=self.operation.pk).exists())
