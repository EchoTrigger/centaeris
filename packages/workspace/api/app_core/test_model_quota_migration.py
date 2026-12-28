"""Upgrade both usage attribution and IAM histories without changing receipts."""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from .migration_testing import isolated_migration_database


class ModelQuotaMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_preserves_usage_and_attribution_from_attributed_and_iam_databases(self):
        target = [("app_core", "0111_workspace_model_quotas")]
        for start in ("0110_model_usage_attribution", "0099_effective_group_membership"):
            previous = [("app_core", start)]
            with self.subTest(start=start), isolated_migration_database(previous) as db:
                alias = db.alias
                old = MigrationExecutor(db).loader.project_state(previous).apps
                models = old.get_model("app_core", "ModelConfig").objects.using(alias)
                config = models.create()
                before = old.get_model("app_core", "ModelRunLog").objects.using(alias)
                historical = before.create(
                    agentRunId="old", modelConfig_id=config.pk, status="error",
                    promptTokens=12345, completionTokens=0, totalTokens=None, error="cancelled",
                )
                if start == "0110_model_usage_attribution":
                    before.filter(pk=historical.pk).update(
                        reasoningTokens=2**32, cacheCreationInputTokens=0,
                        workspaceId="ws", userId=2**33, admittedAt=historical.createdAt,
                        receiptDigest="f" * 64,
                    )
                model = models.values().get(pk=config.pk)
                facts = before.values().get(pk=historical.pk)

                executor = MigrationExecutor(db)
                executor.migrate(target)
                current = executor.loader.project_state(target).apps
                self.assertFalse(current.get_model("app_core", "ModelQuota").objects.using(alias).exists())
                configs = current.get_model("app_core", "ModelConfig").objects.using(alias)
                self.assertEqual(configs.values().get(pk=config.pk), model)
                receipts = current.get_model("app_core", "ModelRunLog").objects.using(alias)
                self.assertEqual(
                    receipts.values().get(pk=historical.pk),
                    {"reasoningTokens": None, "cacheCreationInputTokens": None,
                     "workspaceId": None, "userId": None, "admittedAt": None,
                     "receiptDigest": None, **facts, "sharedQuotaIds": None,
                     "estimatedTokens": None, "requestFingerprint": None,
                     "quotaCleanupAt": None},
                )
                reservation = {
                    "sharedQuotaIds": ["groupA", "groupB"], "estimatedTokens": 2**32,
                    "requestFingerprint": "a" * 64,
                    "quotaCleanupAt": historical.createdAt,
                }
                new = receipts.create(modelConfig_id=config.pk, agentRunId="new", status="pending", **reservation)
                self.assertEqual(receipts.values(*reservation).get(pk=new.pk), reservation)
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", [alias])
                self.assertIsNone(cursor.fetchone())
