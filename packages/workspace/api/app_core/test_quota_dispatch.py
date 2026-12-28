"""Exercise the production Rust transaction against a migrated Django database."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TransactionTestCase

from .agent_run_authorization_factory import create_agent_run_authorization
from .credentials import encrypt_credential_secret
from .environment_lifecycle import acquire_environment_controller
from .http.internal_model import NATIVE_MODEL_AUTHORITY_SQL
from .models import (
    AgentRun, ModelConfig, ModelProvider, ModelQuota, ModelRunLog, ProviderCredential,
    Session, Workspace, WorkspaceGroup, WorkspaceMembership,
)
from .runtime_schema_test_helpers import isolate_runtime_schema


class ModelQuotaDispatchTests(TransactionTestCase):
    serialized_rollback = True

    def runtime(self, actors):
        db = connection.settings_dict
        self.assertTrue(db["NAME"].startswith("test_"))
        host = db["HOST"]
        if ":" in host:
            host = f"[{host}]"
        url = "postgresql://{}:{}@{}:{}/{}".format(
            quote(db["USER"], safe=""), quote(db["PASSWORD"], safe=""), host, db["PORT"],
            quote(db["NAME"], safe=""),
        )
        name = "native_model::quota::tests::django_quota_dispatch"
        executable = os.environ.get("CENTAERIS_TEST_RUNTIME_EXECUTABLE")
        command = ([executable, name] if executable else
                   ["cargo", "test", "--locked", "-p", "runtime_server", name, "--"])
        result = subprocess.run(
            [*command, "--exact", "--ignored", "--nocapture"],
            cwd=Path(__file__).resolve().parents[4],
            env={**os.environ, "CENTAERIS_QUOTA_TEST_DATABASE": url,
                 "CENTAERIS_QUOTA_TEST_ACTORS": json.dumps(actors)},
            capture_output=True, text=True, encoding="utf-8", timeout=300,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("quota-dispatch-ok", result.stdout)

    def actor(self, user):
        session = Session.objects.create(workspace=self.workspace, owner=user)
        run = AgentRun.objects.create(workspace=self.workspace, session=session, user=user,
                                      modelConfig=self.model, prompt="fixture")
        auth = create_agent_run_authorization(run, image_digest="sha256:" + "0" * 64)
        job, lease = "agent_run.lifecycle:" + run.pk, "worker:quota:" + run.pk
        with connection.cursor() as cursor:
            cursor.execute("""
                WITH clock AS (SELECT (extract(epoch FROM clock_timestamp())*1000)::bigint AS ts)
                INSERT INTO runtime.runtime_jobs(job_id, job_kind, status, run_at_ms, lease_owner,
                    lease_expires_at_ms, backoff_policy_json, idempotency_key, session_id, payload_ref,
                    created_at_ms, updated_at_ms, heartbeat_at_ms, lease_purpose)
                SELECT %s, 'agent_run.lifecycle', 'running', ts, %s, ts+180000, '{}', %s, %s, %s,
                       ts, ts, ts, 'execute' FROM clock""",
                [job, lease, job + ":" + auth.digest, session.pk, "record:agent_run:" + run.pk])
        acquire_environment_controller(run.pk, lease)
        with connection.cursor() as cursor:
            cursor.execute(NATIVE_MODEL_AUTHORITY_SQL,
                           [run.pk, auth.pk, auth.digest, lease, self.model.provider_id, None, None])
            stamp, _ = cursor.fetchone()
        return {
            "agentRunId": run.pk, "userId": str(user.pk), "workspaceId": self.workspace.pk,
            "modelConfigRef": self.model.pk, "authorizationRef": auth.pk, "authorizationDigest": auth.digest,
            "leaseOwner": lease, "providerId": self.model.provider_id,
            "digest": "sha256:" + hashlib.sha256(stamp.encode()).hexdigest(),
        }

    def test_two_runtime_pools_share_one_budget_and_settle_once(self):
        isolate_runtime_schema(self)
        self.runtime([])  # Bootstrap the real Runtime schema before acquiring execution leases.
        users = [get_user_model().objects.create_user(username=name) for name in ("quota-a", "quota-b")]
        self.workspace = Workspace.objects.create(name="Shared quota", createdBy=users[0])
        group = WorkspaceGroup.objects.create(workspace=self.workspace, name="Research", createdBy=users[0])
        for user in users:
            group.members.add(WorkspaceMembership.objects.create(workspace=self.workspace, user=user, role="member"))
        provider = ModelProvider.objects.create(workspace=self.workspace, displayName="Fixture",
                                               api="openai-responses", apiBase="https://models.example.invalid/v1")
        ProviderCredential.objects.create(provider=provider, displayName="Fixture credential",
                                          encryptedSecret=encrypt_credential_secret("synthetic"),
                                          createdBy=users[0], updatedBy=users[0])
        self.model = ModelConfig.objects.create(provider=provider, modelName="fixture-model")
        shared = ModelQuota.objects.create(workspace=self.workspace, group=group, scope="shared",
                                           limit=1_000_000, windowKind="rolling", durationSeconds=18000)
        ModelQuota.objects.create(workspace=self.workspace, group=group, scope="member",
                                  limit=1_000_000, windowKind="rolling", durationSeconds=18000)
        self.runtime([self.actor(user) for user in users])
        rows = ModelRunLog.objects.filter(workspaceId=self.workspace.pk)
        self.assertEqual(rows.count(), 11)
        self.assertEqual(rows.filter(status="not_sent", estimatedTokens=0, totalTokens=None).count(), 1)
        self.assertEqual(rows.filter(sharedQuotaIds=[shared.pk]).count(), 11)
        self.assertEqual(rows.filter(status="pending", estimatedTokens=150_000, totalTokens=None).count(), 6)
        self.assertEqual(rows.filter(status="success", totalTokens=0, estimatedTokens=150_000).count(), 1)
        self.assertEqual(rows.filter(status="error", totalTokens=10_000, error="").count(), 1)
        rejected = rows.get(status="error", error="provider_rate_limited")
        self.assertIsNone(rejected.totalTokens)
        self.assertEqual(rejected.estimatedTokens, 0)
        supplemented = rows.get(status="success", totalTokens=52_000)
        self.assertEqual((supplemented.promptTokens, supplemented.completionTokens), (50_000, 2_000))
        self.assertEqual(supplemented.cacheCreationInputTokens, 0)
