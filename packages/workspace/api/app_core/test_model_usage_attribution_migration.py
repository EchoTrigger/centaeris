"""Do not backfill admission or identity from incomplete historical evidence."""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from .migration_testing import isolated_migration_database


class ModelUsageAttributionMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_preserves_old_receipts_without_inventing_an_actor_or_dispatch_time(self):
        previous = [("app_core", "0109_model_run_log_token_counts")]
        target = [("app_core", "0110_model_usage_attribution")]
        with isolated_migration_database(previous) as db:
            alias = db.alias
            old = MigrationExecutor(db).loader.project_state(previous).apps
            config = old.get_model("app_core", "ModelConfig").objects.using(alias).create()
            before = old.get_model("app_core", "ModelRunLog").objects.using(alias)
            original = before.create(
                modelConfig_id=config.pk, agentRunId="historical-run", status="error", error="cancelled",
                promptTokens=2**32, completionTokens=17, totalTokens=None, promptCacheHitTokens=0,
                promptCacheMissTokens=2**32, cacheCreationInputTokens=1024, reasoningTokens=12,
            )
            facts = before.values().get(pk=original.pk)

            executor = MigrationExecutor(db)
            executor.migrate(target)
            current = executor.loader.project_state(target).apps
            receipts = current.get_model("app_core", "ModelRunLog").objects.using(alias)
            self.assertEqual(
                receipts.values().get(pk=original.pk),
                {**facts, "workspaceId": None, "userId": None, "admittedAt": None,
                 "receiptDigest": None},
            )
            values = {
                "workspaceId": "ws", "userId": 2**33, "admittedAt": original.createdAt,
                "receiptDigest": "b" * 64,
            }
            new = receipts.create(modelConfig_id=config.pk, agentRunId="new", status="success", **values)
            self.assertEqual(receipts.values(*values).get(pk=new.pk), values)
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", [alias])
            self.assertIsNone(cursor.fetchone())
