"""New one-time SAML and logout records must not change an outstanding OAuth login."""
from datetime import timedelta

from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from .migration_testing import isolated_migration_database


class FederatedExchangeMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_oauth_attempt_survives_upgrade(self):
        previous = [("app_core", "0096_identity_group_eligibility")]
        current = [("app_core", "0097_federated_sign_in_exchange")]
        with isolated_migration_database(previous) as db:
            executor = MigrationExecutor(db)
            apps = executor.loader.project_state(previous).apps

            def records(name):
                return apps.get_model("app_core", name).objects.using(db.alias)

            attempt = records("SsoAuthorizationAttempt").create(
                provider_id="existing", state_digest="a" * 64, provider_fingerprint="b" * 64,
                provider_revision="c" * 64, session_digest="d" * 64, purpose="login",
                return_to="/workspaces", expires_at=timezone.now() + timedelta(minutes=5),
            )
            before = records("SsoAuthorizationAttempt").values().get(pk=attempt.pk)
            executor.migrate(current)
            apps = executor.loader.project_state(current).apps
            self.assertEqual(records("SsoAuthorizationAttempt").values().get(pk=attempt.pk), before)
            self.assertFalse(records("SamlExchange").exists())
            self.assertFalse(records("UpstreamLogoutWindow").exists())
