"""Verify actual HTTP retries and the upgrade from the last directory-free schema."""
from concurrent.futures import ThreadPoolExecutor
import secrets
from threading import Barrier

import requests
from django.db.migrations.executor import MigrationExecutor
from django.test import LiveServerTestCase, TransactionTestCase, override_settings
from django.utils import timezone

from .identity import register_provider
from .login_sessions import digest
from .migration_testing import isolated_migration_database
from .models import DirectoryConnection, DirectoryUser
from .sso_config import provider_for
from .test_scim import CORE, MEDIA, SCIM, provider
from .test_sso import BrowserFlow


@override_settings(SSO_PROVIDERS=[provider("okta", "https://org.example.com")])
class DirectoryHttpTests(BrowserFlow, LiveServerTestCase):
    serialized_rollback = True
    host = "127.0.0.1"

    def test_same_name_creation_and_conditional_write_serialize(self):
        register_provider(provider_for("okta").source)
        credential = "cdir_" + secrets.token_urlsafe(32)
        DirectoryConnection.objects.create(provider_id="okta", token_digest=digest("scim-token", credential))
        endpoint = self.live_server_url + SCIM + "/Users"
        headers = {"Authorization": "Bearer " + credential, "Content-Type": MEDIA}
        profile = {"schemas": [CORE + "User"], "userName": "member", "externalId": "stable"}
        ready = Barrier(2, timeout=15)

        def send(method, url, payload):
            with requests.Session() as session:
                session.trust_env = False
                ready.wait()
                response = session.request(method, url, headers=headers, json=payload, timeout=20, allow_redirects=False)
                self.assertEqual(response.headers["Content-Type"], MEDIA)
                return response

        with ThreadPoolExecutor(max_workers=2) as executor:
            attempts = [executor.submit(send, "POST", endpoint, profile) for _ in range(2)]
            responses = [result.result(timeout=30) for result in attempts]
            self.assertCountEqual([item.status_code for item in responses], [201, 409])
            created = next(item for item in responses if item.status_code == 201)
            self.assertEqual(DirectoryUser.objects.count(), 1)
            headers["If-Match"] = created.headers["ETag"]
            target = endpoint + "/" + created.json()["id"]
            updates = [executor.submit(send, "PUT", target, {**profile, "userName": value})
                       for value in ("first", "second")]
            responses = [result.result(timeout=30) for result in updates]
            self.assertCountEqual([item.status_code for item in responses], [200, 412])
            saved = next(item for item in responses if item.status_code == 200)
            self.assertEqual(DirectoryUser.objects.get().user_name, saved.json()["userName"])


class DirectoryUpgradeTests(TransactionTestCase):
    serialized_rollback = True

    def test_existing_subject_and_manual_rights_survive_without_auto_enrollment(self):
        previous = [("app_core", "0099_effective_group_membership")]
        current = [("app_core", "0101_directory_group_access")]
        with isolated_migration_database(previous) as db:
            apps = MigrationExecutor(db).loader.project_state(previous).apps

            def rows(name):
                return apps.get_model("app_core", name).objects.using(db.alias)

            account = apps.get_model("auth", "User").objects.using(db.alias).create(username="existing")
            workspace = rows("Workspace").create(name="Workspace", createdBy_id=account.pk)
            member = rows("WorkspaceMembership").create(workspace=workspace, user_id=account.pk, role="member")
            team = rows("WorkspaceGroup").create(workspace=workspace, name="Manual", createdBy_id=account.pk)
            team.members.add(member)
            registration = rows("IdentityProviderRegistration").create(
                provider_id="company", owner="deployment", protocol="oidc", fingerprint="a" * 64, active_revision="b" * 64,
            )
            linked = rows("ExternalIdentity").create(
                provider_id=registration.pk, provider_fingerprint=registration.fingerprint,
                user_id=account.pk, subject="prior-sign-in",
            )
            cutoff = timezone.now()
            rows("IdentitySubjectState").create(
                provider=registration, subject_digest="c" * 64, observed_at=cutoff, enabled=False, changed_at=cutoff,
            )
            for _ in range(2):
                MigrationExecutor(db).migrate(current)
            apps = MigrationExecutor(db).loader.project_state(current).apps
            self.assertEqual(rows("ExternalIdentity").get(pk=linked.pk).subject, "prior-sign-in")
            self.assertEqual(rows("IdentitySubjectState").get().changed_at, cutoff)
            self.assertFalse(rows("DirectoryUser").exists() or rows("DirectoryConnection").exists())
            with db.cursor() as cursor:
                cursor.execute("SELECT membership_id, group_id FROM app_core_effective_group_membership")
                self.assertEqual(cursor.fetchall(), [(member.pk, team.pk)])
            rows("DirectoryConnection").create(provider_id=registration.pk)
            with self.assertRaisesRegex(RuntimeError, "Cannot discard provisioned identities"):
                MigrationExecutor(db).migrate(previous)
            self.assertEqual(rows("DirectoryConnection").get().pk, registration.pk)
