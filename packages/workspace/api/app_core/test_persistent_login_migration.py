"""Existing browser credentials have one authority after the forward upgrade."""
from datetime import timedelta
from importlib import import_module
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TransactionTestCase, override_settings
from django.utils import timezone

from .migration_testing import isolated_migration_database, migrate_current


class PersistentBrowserLoginMigrationTests(TransactionTestCase):
    serialized_rollback = True
    migrate_from = [("app_core", "0002_persistent_app_delegations"), ("sessions", "0001_initial")]
    migrate_to = [("app_core", "0003_persistent_browser_login")]

    def test_old_signed_bytes_keys_and_deadlines_move_without_reviving_expired_credentials(self):
        with isolated_migration_database(self.migrate_from, route_current_models=True) as isolated:
            alias = isolated.alias
            old = MigrationExecutor(isolated).loader.project_state(self.migrate_from).apps
            legacy = old.get_model("sessions", "Session").objects.using(alias)
            now = timezone.now()
            rows = [
                {"session_key": "valid-browser", "session_data": "signed-raw-credential-unchanged",
                 "expire_date": now + timedelta(hours=1)},
                {"session_key": "expired-browser", "session_data": "expired-signed-bytes-unchanged",
                 "expire_date": now - timedelta(hours=1)},
            ]
            for row in rows:
                legacy.create(**row)
            executor = MigrationExecutor(isolated)
            executor.migrate(self.migrate_to)
            current = executor.loader.project_state(self.migrate_to).apps
            moved = current.get_model("app_core", "BrowserLoginSession").objects.using(alias)
            self.assertEqual(list(moved.order_by("session_key").values()),
                             sorted(rows, key=lambda row: row["session_key"]))
            self.assertFalse(current.get_model("sessions", "Session").objects.using(alias).exists())
            migrate_current(isolated)
            store = import_module("app_core.persistent_sessions").SessionStore
            loaded = store("valid-browser")._get_session_from_db()
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded._state.db, alias)
            self.assertIsNone(store("expired-browser")._get_session_from_db())

    def test_downgrade_with_credentials_is_refused_before_their_table_can_be_dropped(self):
        with isolated_migration_database(self.migrate_to) as isolated:
            current = MigrationExecutor(isolated).loader.project_state(self.migrate_to).apps
            sessions = current.get_model("app_core", "BrowserLoginSession").objects.using(isolated.alias)
            sessions.create(session_key="persistent-browser", session_data="unchanged", expire_date=None)
            with self.assertRaisesRegex(RuntimeError, "browser credentials"):
                MigrationExecutor(isolated).migrate(self.migrate_from)
            self.assertEqual(sessions.get(session_key="persistent-browser").session_data, "unchanged")

    def test_migrated_real_login_adopts_policy_and_logout_has_no_legacy_fallback(self):
        with isolated_migration_database(self.migrate_from, route_current_models=True) as isolated:
            alias = isolated.alias
            executor = MigrationExecutor(isolated)
            user = get_user_model().objects.create_user(username="old-login-upgrade")
            self.assertEqual(user._state.db, alias)
            now = timezone.now()
            browser = Client()
            expired_browser = Client()
            with override_settings(SESSION_ENGINE="django.contrib.sessions.backends.db", SESSION_COOKIE_AGE=8 * 60 * 60):
                with patch("django.utils.timezone.now", return_value=now):
                    browser.force_login(user)
                key = browser.session.session_key
                with patch("django.utils.timezone.now", return_value=now - timedelta(hours=9)):
                    expired_browser.force_login(user)
            old = executor.loader.project_state(self.migrate_from).apps.get_model("sessions", "Session").objects.using(alias)
            original = old.get(pk=key)
            original_data, original_expiry = original.session_data, original.expire_date
            executor = MigrationExecutor(isolated)
            executor.migrate(self.migrate_to)
            current = executor.loader.project_state(self.migrate_to).apps
            login = current.get_model("app_core", "BrowserLoginSession").objects.using(alias)
            migrated = login.get(pk=key)
            self.assertEqual((migrated.session_data, migrated.expire_date), (original_data, original_expiry))
            previous = [("app_core", "0101_directory_group_access")]
            old_session = MigrationExecutor(isolated).migrate(previous).apps.get_model("app_core", "BrowserLoginSession")
            old_session.objects.using(alias).filter(pk=key).update(
                proof_digest="a" * 64, proof_expires_at=now + timedelta(minutes=1), reauthenticated_at=now,
            )
            latest = migrate_current(isolated).get_model("app_core", "BrowserLoginSession")
            login = latest.objects.using(alias)
            self.assertEqual(login.get(pk=key).session_data, original_data)
            removed = {"proof_digest", "proof_expires_at", "reauthenticated_at"}
            with isolated.cursor() as cursor:
                columns = isolated.introspection.get_table_description(cursor, latest._meta.db_table)
            self.assertTrue(removed.isdisjoint(column.name for column in columns))
            with patch("django.utils.timezone.now", return_value=now + timedelta(hours=7)):
                self.assertEqual(browser.get("/api/me").status_code, 200)
                self.assertEqual(expired_browser.get("/api/me").status_code, 401)
                self.assertEqual(browser.session.session_key, key)
                self.assertEqual(login.get(pk=key).expire_date, now + timedelta(hours=7, days=30))
                csrf = browser.get("/api/csrf").json()["csrfToken"]
                with transaction.atomic(using=alias):
                    self.assertEqual(browser.post("/api/logout", HTTP_X_CSRFTOKEN=csrf).status_code, 200)
            self.assertFalse(login.filter(pk=key).exists())
            self.assertFalse(old.filter(pk=key).exists())
            browser.cookies["sessionid"] = key
            self.assertEqual(browser.get("/api/me").status_code, 401)

    def test_only_unbounded_password_sessions_get_a_transition_deadline(self):
        previous = [("app_core", "0091_federated_sessions")]
        target = [("app_core", "0103_browser_session_retention")]
        with isolated_migration_database(previous) as isolated:
            executor = MigrationExecutor(isolated)
            before = executor.loader.project_state(previous).apps
            sessions = before.get_model("app_core", "BrowserLoginSession").objects.using(isolated.alias)
            now = timezone.now()
            local = sessions.create(session_key="active-local", session_data="signed", user_id=1)
            expired = sessions.create(session_key="expired-local", user_id=1, expire_date=now - timedelta(hours=1))
            bounded = sessions.create(session_key="short-local", user_id=1, expire_date=now + timedelta(minutes=5))
            external = sessions.create(session_key="external", external_identity_id="provider", user_id=1,
                                       expire_date=now + timedelta(days=1))
            incomplete = sessions.create(session_key="incomplete", external_identity_id="provider", user_id=1)
            with patch("django.utils.timezone.now", return_value=now):
                executor.migrate(target)
            MigrationExecutor(isolated).migrate(target)
            after = executor.loader.project_state(target).apps
            logins = after.get_model("app_core", "BrowserLoginSession").objects.using(isolated.alias)
            upgraded = logins.get(pk=local.pk)
            self.assertEqual(upgraded.expire_date, now + timedelta(days=30))
            self.assertEqual((upgraded.login_id, upgraded.session_data), (local.login_id, local.session_data))
            self.assertIsNone(upgraded.last_seen_at)
            self.assertIsNone(upgraded.authenticated_at)
            self.assertEqual(logins.get(pk=incomplete.pk).expire_date, now)
            for row in (expired, bounded, external):
                self.assertEqual(logins.get(pk=row.pk).expire_date, row.expire_date)
