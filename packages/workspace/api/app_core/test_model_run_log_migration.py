"""Forward migration coverage for the token counts persisted on each model run."""
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from .migration_testing import isolated_migration_database


class ModelRunLogMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_preserves_historical_usage_and_records_nullable_64_bit_counts(self):
        for start in ("0087_remove_installation_token", "0108_merge_0103_and_0107"):
            with self.subTest(start=start):
                self.check_upgrade(start)

    def check_upgrade(self, start):
        previous = [("app_core", start)]
        target = [("app_core", "0109_model_run_log_token_counts")]
        counters = (
            "promptTokens", "completionTokens", "totalTokens",
            "promptCacheHitTokens", "promptCacheMissTokens",
            "cacheCreationInputTokens", "reasoningTokens",
        )
        with isolated_migration_database(previous) as database:
            executor = MigrationExecutor(database)
            old = executor.loader.project_state(previous).apps
            model = old.get_model("app_core", "ModelConfig").objects.using(database.alias).create()
            historical = old.get_model("app_core", "ModelRunLog").objects.using(database.alias)
            receipt = historical.create(
                agentRunId="historical", modelConfig_id=model.pk, status="success",
                promptTokens=2**31 - 1, completionTokens=0, totalTokens=None,
                promptCacheHitTokens=None, promptCacheMissTokens=17,
            )
            before = historical.values().get(pk=receipt.pk)

            executor.migrate(target)
            current = executor.loader.project_state(target).apps
            logs = current.get_model("app_core", "ModelRunLog").objects.using(database.alias)
            self.assertEqual(
                logs.values().get(pk=receipt.pk),
                {**before, "cacheCreationInputTokens": None, "reasoningTokens": None},
            )
            for value in (None, 0, 2**31, 2**63 - 1):
                with self.subTest(value=value):
                    usage = dict.fromkeys(counters, value)
                    log = logs.create(
                        agentRunId="new", modelConfig_id=model.pk, status="success", **usage,
                    )
                    self.assertEqual(logs.values(*counters).get(pk=log.pk), usage)
