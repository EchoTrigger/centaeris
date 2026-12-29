"""Exercise released login records and signed browser sessions on an isolated database."""
from datetime import timedelta
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import requests

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TransactionTestCase, override_settings
from django.utils import timezone

from .migration_testing import isolated_migration_database, migrate_current
from .oauth_testing import oauth_configuration, oauth_server


FINGERPRINT = "05bd3dd8d71f97c03785efe664db5521160da4ce8f49e0f6fdd4a8aad571497e"
PROVIDER = {
    "providerId": "example", "displayName": "New label", "clientId": "sample-client",
    "clientSecret": "synthetic-rotated-secret", "subjectField": "sub",
    "authorizeUrl": "https://id.example.test/auth", "tokenUrl": "https://id.example.test/token",
    "userinfoUrl": "https://id.example.test/profile",
}


class IdentityProviderMigrationTests(TransactionTestCase):
    serialized_rollback = True
    previous = [("app_core", "0087_remove_installation_token")]
    target = [("app_core", "0088_identity_provider_registration")]

    @override_settings(SSO_PROVIDERS=[PROVIDER], WEB_ORIGIN="https://app.example.test")
    def test_deployment_registers_once_and_rejects_namespace_changes_before_any_login(self):
        with isolated_migration_database(self.previous) as db:
            def migrate(*targets):
                call_command("migrate", *targets, database=db.alias, interactive=False, verbosity=0)

            migrate("app_core", "0087")
            self.assertNotIn("app_core_identityproviderregistration", db.introspection.table_names())
            migrate()
            migrate()
            apps = MigrationExecutor(db).loader.project_state(self.target).apps
            registrations = apps.get_model("app_core", "IdentityProviderRegistration").objects.using(db.alias)
            revisions = apps.get_model("app_core", "IdentityProviderRevision").objects.using(db.alias)
            events = apps.get_model("app_core", "IdentityAuditEvent").objects.using(db.alias)
            self.assertEqual(registrations.get().fingerprint, FINGERPRINT)
            self.assertEqual(revisions.get().pk, events.get().revision)
            self.assertFalse(get_user_model().objects.using(db.alias).exists())
            with self.settings(SSO_PROVIDERS=[]):
                migrate()
            changed = {**PROVIDER, "clientId": "different-private-client"}
            separate = {**PROVIDER, "providerId": "independent"}
            with self.settings(SSO_PROVIDERS=[changed, separate]):
                migrate()
            self.assertEqual(registrations.get(pk="example").fingerprint, FINGERPRINT)
            self.assertEqual(registrations.get(pk="independent").fingerprint, FINGERPRINT)
            self.assertEqual(revisions.count(), 2)
            rejected = events.get(outcome="rejected")
            self.assertEqual((rejected.provider_id, rejected.reason_code), ("example", "sso_provider_changed"))
            for private in (PROVIDER["clientSecret"], PROVIDER["authorizeUrl"], changed["clientId"]):
                self.assertNotIn(private, str(list(events.values())))
            from .models import IdentityProviderRegistration
            self.assertFalse(IdentityProviderRegistration.objects.filter(pk="independent").exists())
            managed = IdentityProviderRegistration.objects.using(db.alias).filter(pk="example")
            managed.update(enabled=False, access_revision=1)
            migrate()
            self.assertFalse(managed.values_list("enabled", flat=True).get())

    @override_settings(SSO_PROVIDERS=[PROVIDER], WEB_ORIGIN="https://app.example.test")
    def test_registration_preserves_signed_sessions_account_bindings_and_memberships(self):
        with isolated_migration_database(self.previous, route_current_models=True) as db:
            old = MigrationExecutor(db).loader.project_state(self.previous).apps
            owner = get_user_model().objects.create_user(
                username="existing@example.test", email="existing@example.test", password="synthetic-password")
            member = get_user_model().objects.create_user(username="no-email")
            workspace = old.get_model("app_core", "Workspace").objects.create(name="Existing", createdBy_id=owner.pk)
            old.get_model("app_core", "Installation").objects.update(
                status="complete", admin_id=owner.pk, workspace_id=workspace.pk)
            memberships = old.get_model("app_core", "WorkspaceMembership").objects
            memberships.create(user_id=owner.pk, workspace_id=workspace.pk, role="owner")
            membership = memberships.create(user_id=member.pk, workspace_id=workspace.pk, role="member")
            group = old.get_model("app_core", "WorkspaceGroup").objects.create(
                workspace_id=workspace.pk, name="Existing group", createdBy_id=owner.pk)
            group.members.add(membership)
            bindings = old.get_model("app_core", "ExternalIdentity").objects
            for user in (member, owner):
                identity = bindings.create(provider_id="example", provider_name="Old label", user_id=user.pk,
                                           subject=f"private-{user.pk}", provider_fingerprint=FINGERPRINT)
            attempt = old.get_model("app_core", "SsoAuthorizationAttempt").objects.create(
                state_digest="a" * 64, session_digest="b" * 64, provider_id="example",
                provider_fingerprint=FINGERPRINT, purpose="login", return_to="/",
                expires_at=timezone.now() + timedelta(minutes=5))
            local, external = Client(), Client()
            # Use the released decoder and old schema. Current login models have more columns.
            with self.settings(SESSION_ENGINE="django.contrib.sessions.backends.db"):
                for browser in (local, external):
                    browser.force_login(owner)
                    session = browser.session
                    if browser is external:
                        session["externalIdentityId"] = identity.pk
                    old.get_model("app_core", "BrowserLoginSession").objects.create(
                        session_key=session.session_key, session_data=session.encode(dict(session)), expire_date=None)
                    session.delete()

            def snapshot(apps):
                return {name: list(apps.get_model("app_core", name).objects.using(db.alias).order_by("pk").values())
                        for name in ("ExternalIdentity", "Workspace", "WorkspaceMembership", "WorkspaceGroup",
                                     "WorkspaceGroup_members", "BrowserLoginSession")}

            original = snapshot(old)
            MigrationExecutor(db).migrate(self.target)
            MigrationExecutor(db).migrate(self.target)
            current = MigrationExecutor(db).loader.project_state(self.target).apps
            self.assertEqual(snapshot(current), original)
            self.assertEqual(get_user_model().objects.get(pk=member.pk).email, "")
            self.assertTrue(get_user_model().objects.get(pk=owner.pk).check_password("synthetic-password"))
            self.assertIsNotNone(current.get_model("app_core", "SsoAuthorizationAttempt").objects.get(
                pk=attempt.pk).consumed_at)
            registration = current.get_model("app_core", "IdentityProviderRegistration").objects.get()
            self.assertEqual((registration.pk, registration.fingerprint), ("example", FINGERPRINT))
            imported = current.get_model("app_core", "IdentityAuditEvent").objects.get()
            self.assertEqual((imported.action, imported.provider_id), ("provider_imported", "example"))
            # Exercise each rollback guard before crossing irreversible migrations.
            with self.assertRaisesRegex(RuntimeError, "Cannot discard"):
                MigrationExecutor(db).migrate(self.previous)
            self.assertIn(self.target[0], MigrationExecutor(db).loader.applied_migrations)
            access = MigrationExecutor(db).migrate([("app_core", "0092_identity_provider_access")]).apps
            managed = access.get_model("app_core", "IdentityProviderRegistration").objects.filter(pk=registration.pk)
            managed.update(enabled=False)
            with self.assertRaisesRegex(RuntimeError, "Cannot discard disabled identity providers"):
                MigrationExecutor(db).migrate([("app_core", "0091_federated_sessions")])
            self.assertFalse(managed.get().enabled)
            managed.update(enabled=True)

            # Both original signed credentials survived registration byte for byte.
            # Now upgrade to the current runtime before exercising the browser.
            migrate_current(db)
            migrate_current(db)
            from .models import BrowserLoginSession, IdentityProviderRegistration
            kept = IdentityProviderRegistration.objects.get(pk=registration.pk)
            self.assertEqual((kept.enabled, kept.access_revision, kept.fingerprint), (True, 0, FINGERPRINT))
            db_login = BrowserLoginSession.objects.using(db.alias).get(pk=local.session.session_key)
            self.assertIsNone(db_login.last_seen_at)
            self.assertGreater(db_login.expire_date, timezone.now() + timedelta(days=29))
            self.assertEqual(local.get("/api/me").json()["user"]["id"], str(owner.pk))
            db_login.refresh_from_db(using=db.alias)
            self.assertIsNotNone(db_login.last_seen_at)
            self.assertEqual(external.get("/api/me").status_code, 401)
            rows = local.get("/api/account/login-sessions").json()["sessions"]
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["isCurrent"])
            self.assertIsNone(rows[0]["authenticatedAt"])
            self.assertEqual(rows[0]["expiresAt"], db_login.expire_date.isoformat())
            self.assertIsNone(rows[0]["deviceName"])
            with self.settings(SSO_PROVIDERS=[{**PROVIDER, "clientId": "new-client"}]):
                self.assertEqual(external.get("/api/me").status_code, 401)
                self.assertEqual(local.get("/api/me").status_code, 200)

    def test_conflicts_and_malformed_fingerprints_abort_without_exposing_identity_data(self):
        with isolated_migration_database(self.previous) as db:
            old = MigrationExecutor(db).loader.project_state(self.previous).apps
            bindings = old.get_model("app_core", "ExternalIdentity").objects
            for index in range(2):
                user = old.get_model("auth", "User").objects.create(username=f"user-{index}")
                binding = bindings.create(provider_id="example", provider_name="Sensitive Label",
                                          user_id=user.pk, subject=f"person-{index}@example.test",
                                          provider_fingerprint=FINGERPRINT)
            for invalid in ("f" * 64, "malformed"):
                bindings.filter(pk=binding.pk).update(provider_fingerprint=invalid)
                with self.assertRaisesRegex(RuntimeError, "conflicting OAuth registrations") as caught:
                    MigrationExecutor(db).migrate(self.target)
                for private in (invalid, FINGERPRINT, "Sensitive Label", "person-", "@example.test"):
                    self.assertNotIn(private, str(caught.exception))
                self.assertNotIn(self.target[0], MigrationExecutor(db).loader.applied_migrations)
                self.assertEqual(bindings.count(), 2)
            bindings.filter(pk=binding.pk).update(provider_fingerprint=FINGERPRINT)
            MigrationExecutor(db).migrate(self.target)
            self.assertIn(self.target[0], MigrationExecutor(db).loader.applied_migrations)

    @override_settings(WEB_ORIGIN="http://testserver", DEBUG=True, SSO_ALLOW_INSECURE_HTTP=True)
    def test_upgraded_numeric_subject_signs_in_with_pkce_and_client_secret_post(self):
        def nested_label(profile):
            return {"id": 42, "attributes": {"label": profile["name"]}}

        with oauth_server(userinfo=nested_label, require_post_auth=True) as server, isolated_migration_database(
            self.previous, route_current_models=True,
        ) as db:
            config = oauth_configuration(server, scope="", subjectField="id", displayNameField="attributes.label",
                                         tokenEndpointAuthMethod="client_secret_post")
            # Reproduce the released five-field registration independently of the current parser.
            legacy = [config[key] for key in ("clientId", "authorizeUrl", "tokenUrl", "userinfoUrl", "subjectField")]
            fingerprint = hashlib.sha256(json.dumps(legacy, separators=(",", ":")).encode()).hexdigest()
            old = MigrationExecutor(db).loader.project_state(self.previous).apps
            owner = old.get_model("auth", "User").objects.create(username="existing-owner")
            workspace = old.get_model("app_core", "Workspace").objects.create(name="Existing", createdBy_id=owner.pk)
            old.get_model("app_core", "Installation").objects.update(
                status="complete", admin_id=owner.pk, workspace_id=workspace.pk)
            old.get_model("app_core", "WorkspaceMembership").objects.create(
                user_id=owner.pk, workspace_id=workspace.pk, role="owner")
            binding = old.get_model("app_core", "ExternalIdentity").objects.create(
                user_id=owner.pk, provider_id="test-oauth", provider_name="Old label", subject="42",
                provider_fingerprint=fingerprint)
            MigrationExecutor(db).migrate(self.target)
            current = migrate_current(db)
            browser = Client(enforce_csrf_checks=True)
            with self.settings(SSO_PROVIDERS=[config]), transaction.atomic(using=db.alias):
                csrf = browser.get("/api/csrf").json()["csrfToken"]
                response = browser.post("/api/sso/test-oauth/login", {"returnTo": "/workspaces"},
                                        content_type="application/json", HTTP_X_CSRFTOKEN=csrf)
                self.assertEqual(response.status_code, 200)
                url = response.json()["authorizationUrl"]
                params = parse_qs(urlsplit(url).query)
                self.assertNotIn("scope", params)
                self.assertEqual(params["code_challenge_method"], ["S256"])
                external = requests.get(url, params={"account": "alice"}, allow_redirects=False, timeout=5)
                self.assertEqual(external.status_code, 302)
                redirect = urlsplit(external.headers["Location"])
                callback = browser.get(redirect.path + "?" + redirect.query)
                self.assertEqual(callback["Location"], "http://testserver/workspaces")
                self.assertEqual(browser.get("/api/me").json()["user"]["id"], str(owner.pk))
                self.assertEqual(browser.session["externalIdentityId"], binding.pk)
                self.assertEqual(current.get_model("app_core", "ExternalIdentity").objects.get().display_name, "Test Alice")
                self.assertEqual(get_user_model().objects.count(), 1)
                events = list(current.get_model("app_core", "IdentityAuditEvent").objects.values())
                self.assertIn("login", [event["action"] for event in events])
                recorded = str(events) + str(dict(browser.session))
                for value in ("'42'", "Test Alice",
                              config["clientSecret"], config["tokenUrl"], params["state"][0]):
                    self.assertNotIn(value, recorded)
