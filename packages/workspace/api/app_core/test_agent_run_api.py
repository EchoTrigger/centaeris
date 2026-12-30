"""Historical upgrades on the path to retiring the external API."""
from datetime import timedelta

from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from .migration_testing import isolated_migration_database


class AgentRunApiCredentialUpgradeTests(TransactionTestCase):
    serialized_rollback = True

    def test_revoked_credentials_are_removed_while_pending_cleanup_survives(self):
        previous = [("app_core", "0046_workspace_owned_resources")]
        target = [("app_core", "0047_one_shot_credential_copy_and_delete")]
        now = timezone.now()
        with isolated_migration_database(previous) as database:
            alias = database.alias
            executor = MigrationExecutor(database)
            old = executor.loader.project_state(previous).apps
            user = old.get_model("auth", "User").objects.using(alias).create(username="issuer")
            workspace = old.get_model("app_core", "Workspace").objects.using(alias).create(
                name="API", createdBy_id=user.pk,
            )
            model = old.get_model("app_core", "ModelConfig").objects.using(alias).create(displayName="Model")
            credentials = old.get_model("app_core", "OneShotCredential").objects.using(alias)
            scope = {"workspace_id": workspace.pk, "user_id": user.pk, "membership_ref": "membership",
                     "modelConfig_id": model.pk, "secretDigest": "a" * 64}
            active = credentials.create(name="Existing", **scope)
            revoked = credentials.create(name="Revoked", revokedAt=now, **scope)
            operations = old.get_model("app_core", "OneShotOperation").objects.using(alias)
            for state in ("pending", "completed"):
                operations.create(
                    credential_id=revoked.pk, operationId=state, requestDigest="b" * 64,
                    agentRunId="run_" + state, sessionId="session_" + state,
                    deadlineAt=now, expiresAt=now + timedelta(hours=24), cleanupStatus=state,
                )

            executor.migrate(target)
            upgraded = executor.loader.project_state(target).apps
            saved = upgraded.get_model("app_core", "OneShotCredential").objects.using(alias).get()
            self.assertEqual(saved.pk, active.pk)
            self.assertEqual(saved.encryptedSecret, "")
            pending = upgraded.get_model("app_core", "OneShotOperation").objects.using(alias).get()
            self.assertEqual(pending.cleanupStatus, "pending")
            self.assertIsNone(pending.credential_id)


class AgentRunApiCleanupUpgradeTests(TransactionTestCase):
    serialized_rollback = True

    def test_existing_cleanup_receipt_has_no_retry_delay_after_upgrade(self):
        previous = [("app_core", "0065_self_deliverable_receipts")]
        target = [("app_core", "0066_agent_run_api_next_cleanup_at")]
        now = timezone.now()
        with isolated_migration_database(previous) as database:
            alias = database.alias
            executor = MigrationExecutor(database)
            old = executor.loader.project_state(previous).apps.get_model("app_core", "AgentRunApiOperation")
            operation = old.objects.using(alias).create(
                operationId="cleanup", requestDigest="b" * 64, agentRunId="run_before_upgrade",
                sessionId="session_before_upgrade", deadlineAt=now, expiresAt=now + timedelta(hours=24),
                cleanupStatus="failed", deliveryClosedAt=now,
            )

            executor.migrate(target)
            upgraded = executor.loader.project_state(target).apps.get_model("app_core", "AgentRunApiOperation")
            receipt = upgraded.objects.using(alias).get(pk=operation.pk)
            self.assertIsNone(receipt.nextCleanupAt)
            self.assertEqual(receipt.acceptedAt, operation.acceptedAt)
            self.assertEqual(receipt.cleanupStatus, "failed")
            self.assertEqual(receipt.deliveryClosedAt, now)
