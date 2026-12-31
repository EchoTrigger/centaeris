"""A directory controls group evidence only after sign-in and explicit management."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from queue import Queue
import time

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase
from django.utils import timezone
from jsonschema import Draft202012Validator

from .effective_groups import effective_group_ids
from .identity import register_provider
from .identity_contract import VerifiedIdentity
from .identity_group_plan import prepare_plan
from .identity_groups import active_group_matches, reconcile_identity_groups, refresh_directory_groups
from .identity_provisioning import subject_digest
from .migration_testing import isolated_migration_database
from .models import (
    DirectoryConnection, DirectoryGroup, DirectoryUser, ExternalIdentity, IdentityAuditEvent, IdentityGroup,
    IdentityGroupMatch, IdentityGroupPause, IdentityGroupRule, IdentityGroupVerification, IdentityProviderRegistration,
    Source, SourceAudience, SourceGrant, SsoAuthorizationAttempt, WorkspaceGroup, WorkspaceMembership,
)
from .shared_source_scope import can_select_shared_sources
from .sso_config import provider_for
from .test_sso import BrowserFlow


def login_provider(key, **options):
    return {
        "providerId": key, "displayName": key, "protocol": "oidc", "issuer": f"https://{key}.example.test",
        "clientId": "directory", "clientSecret": "fixture", **options,
    }


class DirectoryGroupFixture(BrowserFlow):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from api.ninja_api import api

        cls.schema = api.get_openapi_schema()

    def setUp(self):
        super().setUp()
        self.prefix = f"/api/workspaces/{self.workspace.pk}"
        self.enterContext(self.settings(SSO_PROVIDERS=[
            login_provider("main", workspaceIds=[self.workspace.pk]),
            login_provider("outside", workspaceIds=["elsewhere"]),
        ]))
        self.provider = provider_for("main").source
        register_provider(self.provider)
        register_provider(provider_for("outside").source)
        self.registration = IdentityProviderRegistration.objects.get(pk="main")
        self.directory = DirectoryConnection.objects.create(provider=self.registration, managed=True)
        self.team = DirectoryGroup.objects.create(connection=self.directory, display_name="Readers")
        self.other = DirectoryGroup.objects.create(
            connection=DirectoryConnection.objects.create(provider_id="outside", managed=True), display_name="Private",
        )
        self.group = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name="Readers")
        self.rule = {"groupId": self.group.pk, "providerId": "main", "exclusiveSet": "",
                     "directoryGroupId": str(self.team.pk)}
        reader = get_user_model().objects.create_user(username="reader")
        self.member = WorkspaceMembership.objects.create(workspace=self.workspace, user=reader, role="member")
        self.identity = ExternalIdentity.objects.create(
            user=reader, provider_id="main", provider_fingerprint=self.provider.fingerprint, subject="reader",
        )
        self.person = DirectoryUser.objects.create(
            connection=self.directory, user_name="directory-name", external_id="object",
            identity=self.identity, linked_user_id=reader.pk, subject_digest=subject_digest("main", self.identity.subject),
        )
        self.team.members.add(self.person)

    def local_browser(self):
        reader = self.member.user
        reader.set_password(self.password)
        reader.save(update_fields=["password"])
        local = Client(enforce_csrf_checks=True)
        local.force_login(reader)
        return local

    @transaction.atomic
    def verify(self, *attributes):
        principal = VerifiedIdentity("main", self.identity.subject, "", frozenset({"login"}), attributes=attributes,
                                     directory_id=self.person.external_id)
        reconcile_identity_groups(
            self.identity, self.provider, self.registration, principal, SsoAuthorizationAttempt(),
            plan=prepare_plan(principal, self.provider, self.identity.user_id), directory_user=self.person,
        )

    def request(self, method="get", payload=None, *, status=200, browser=None, csrf=True):
        client = browser or self.browser
        path = "/identity-groups" + ("/preview" if method == "post" else "")
        headers = {"HTTP_X_CSRFTOKEN": client.get("/api/csrf").json()["csrfToken"]} if csrf else {}
        response = getattr(client, method)(self.prefix + path, payload, content_type="application/json", **headers)
        self.assertEqual(response.status_code, status, response.content)
        responses = self.schema["paths"]["/api/workspaces/{workspace_id}" + path][method]["responses"]
        definition = next(value for key, value in responses.items() if str(key) == str(status))
        schema = definition["content"]["application/json"]["schema"]
        Draft202012Validator({**schema, "components": self.schema["components"]}).validate(response.json())
        self.assertNotIn(b"directory-name", response.content)
        self.assertNotIn(b"Private", response.content)
        return response.json()

    def update(self, *rules):
        return {"revision": self.request()["revision"], "rules": list(rules)}

    def assert_groups(self, *expected, issued=None):
        matches = active_group_matches(self.workspace.pk, issued_at=issued).filter(verification__membership=self.member)
        self.assertCountEqual(matches.values_list("rule__target_id", flat=True), expected)
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT group_id FROM app_core_effective_group_membership
                WHERE membership_id = %s AND (revoked_at IS NULL OR revoked_at < %s)
            """, [self.member.pk, issued or timezone.now()])
            self.assertCountEqual([row[0] for row in cursor.fetchall()], expected)


class DirectoryGroupTests(DirectoryGroupFixture, TestCase):
    def test_preview_save_rename_delete_and_recreate_with_same_name(self):
        self.assertEqual(self.request()["providers"], [{
            "id": "main", "displayName": "main", "attributes": [],
            "directoryGroups": [{"id": str(self.team.pk), "name": "Readers"}],
        }])
        self.verify()
        payload = self.update(self.rule)
        self.assertEqual(self.request("post", payload), {"affectedGroupIds": [self.group.pk], "conflicts": []})
        self.assert_groups()
        saved = self.request("put", payload)
        self.assertEqual(saved["rules"], [self.rule])
        self.assert_groups(self.group.pk)
        self.assertFalse(self.group.members.exists())
        self.team.display_name = "New name"
        self.team.save()
        self.request("put", {"revision": saved["revision"], "rules": []}, status=409)
        renamed = self.request()
        self.assertEqual(renamed["rules"], [self.rule])
        self.assertEqual(renamed["providers"][0]["directoryGroups"][0]["name"], "New name")
        self.assert_groups(self.group.pk)
        self.team.deleted_at = timezone.now()
        self.team.save()
        refresh_directory_groups(self.directory, {self.person.pk})
        same_name = DirectoryGroup.objects.create(connection=self.directory, display_name=self.team.display_name)
        same_name.members.add(self.person)
        refresh_directory_groups(self.directory, {self.person.pk})
        self.verify()
        self.assert_groups()
        self.assertEqual(self.request("put", self.update(self.rule))["rules"], [self.rule])
        self.request("put", self.update({**self.rule, "directoryGroupId": str(same_name.pk)}))
        self.assert_groups(self.group.pk)

    def test_one_directory_group_cannot_fill_two_slots_in_an_exclusive_set(self):
        other = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name="Writers")
        rule = {**self.rule, "exclusiveSet": "category"}
        payload = self.update(rule, {**rule, "groupId": other.pk})
        self.assertCountEqual(self.request("post", payload)["conflicts"], [
            {"groupId": group.pk, "reason": "exclusive_set"} for group in (self.group, other)
        ])
        self.request("put", payload, status=409)
        self.assertEqual(self.request()["rules"], [])
        payload["rules"][1]["exclusiveSet"] = ""
        self.request("put", payload)

    def test_forbidden_provider_mixed_rule_unauthorized_and_unknown_fields(self):
        payload = self.update(self.rule)
        self.request("put", payload, status=403, csrf=False)
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.member.user)
        self.request(browser=client, status=404)
        self.request("put", payload, browser=client, status=404)
        for changes in [{"directory_group_id": str(self.team.pk)}, {"directoryGroupId": "not-an-id"}, {
            "match": "all", "conditions": [{"attribute": "role", "operator": "exists", "values": []}],
        }]:
            self.request("put", self.update({**self.rule, **changes}), status=400)
        for provider in ["main", "outside"]:
            invalid = self.update({**self.rule, "providerId": provider, "directoryGroupId": str(self.other.pk)})
            self.assertEqual(self.request("post", invalid)["conflicts"],
                             [{"groupId": self.group.pk, "reason": "attribute_unavailable"}])
            self.request("put", invalid, status=409)
        self.assertFalse(IdentityGroupRule.objects.exists())

    def test_registration_only_and_profile_observations_cannot_grant_directory_groups(self):
        self.directory.managed = False
        self.directory.save()
        self.assertEqual(self.request()["providers"], [])
        self.request("put", self.update(self.rule), status=409)
        self.directory.managed = True
        self.directory.save()
        self.request("put", self.update(self.rule))
        principal = VerifiedIdentity("main", self.identity.subject, "", frozenset())
        reconcile_identity_groups(
            self.identity, self.provider, self.registration, principal, SsoAuthorizationAttempt(),
            plan=prepare_plan(principal, self.provider, self.identity.user_id),
        )
        refresh_directory_groups(self.directory)
        self.assert_groups()
        self.verify()
        self.assert_groups(self.group.pk)
        issued = timezone.now()
        self.directory.managed = False
        self.directory.save()
        refresh_directory_groups(self.directory)
        self.assert_groups()
        self.directory.managed = True
        self.directory.save()
        refresh_directory_groups(self.directory)
        self.assert_groups(self.group.pk)
        self.assert_groups(issued=issued)

    def test_directory_and_login_claims_keep_independent_grants_and_cutoffs(self):
        self.enterContext(self.settings(SSO_PROVIDERS=[login_provider("main", allowedAttributes=["role"])]))
        self.provider = provider_for("main").source
        register_provider(self.provider)
        self.registration.active_revision = self.provider.revision
        self.registration.save()
        staff = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name="Staff")
        profile = {"groupId": staff.pk, "providerId": "main", "exclusiveSet": "", "match": "all",
                   "conditions": [{"attribute": "role", "operator": "equals", "values": ["staff"]}]}
        self.request("put", self.update(self.rule, profile))
        self.verify(("role", "staff"))
        self.assert_groups(staff.pk, self.group.pk)
        issued = timezone.now()
        expiry = IdentityGroupVerification.objects.get().expires_at
        self.team.members.remove(self.person)
        refresh_directory_groups(self.directory, {self.person.pk})
        self.assert_groups(staff.pk)
        self.team.members.add(self.person)
        for _ in range(2):
            refresh_directory_groups(self.directory, {self.person.pk})
        self.assertEqual(IdentityGroupVerification.objects.get().expires_at, expiry)
        self.assertEqual(IdentityAuditEvent.objects.filter(action="identity_group_unmatched").count(), 1)
        self.assert_groups(staff.pk, self.group.pk)
        self.assert_groups(staff.pk, issued=issued)
        self.verify()
        self.assert_groups(self.group.pk)
        self.assert_groups(issued=issued)
        self.request("put", self.update({**self.rule, "exclusiveSet": "role"}, {**profile, "exclusiveSet": "role"}))
        self.verify(("role", "staff"))
        self.assert_groups()
        self.team.members.remove(self.person)
        refresh_directory_groups(self.directory, {self.person.pk})
        self.assert_groups(staff.pk)

    def test_unlinking_and_switching_subjects_preserves_only_independent_authority(self):
        self.request("put", self.update(self.rule))
        self.verify()
        reader = self.member.user
        manual = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name="Manual")
        manual.members.add(self.member)
        members = WorkspaceMembership.objects.filter(pk=self.member.pk)
        issued = timezone.now()

        def earlier_grants():
            return set(effective_group_ids(self.workspace.pk, members, issued_at=issued))

        self.assertEqual(earlier_grants(), {manual.pk, self.group.pk})
        local = self.local_browser()
        path = f"/api/account/external-identities/{self.identity.pk}/unlink"
        self.assertEqual(self.post(path, {"currentPassword": self.password}, local).status_code, 200)
        self.assertEqual(earlier_grants(), {manual.pk})
        self.identity = ExternalIdentity.objects.create(
            user=reader, provider_id="main", provider_fingerprint=self.provider.fingerprint, subject="new",
        )
        self.person = DirectoryUser.objects.create(
            connection=self.directory, user_name="new-reader", external_id="new-object",
            identity=self.identity, linked_user_id=reader.pk, subject_digest=subject_digest("main", "new"),
        )
        self.team.members.add(self.person)
        self.verify()
        self.assertEqual(earlier_grants(), {manual.pk})
        self.assertEqual(set(effective_group_ids(self.workspace.pk, members)), {manual.pk, self.group.pk})

    def test_removing_a_mapping_and_recreating_it_does_not_restore_old_authority(self):
        self.request("put", self.update(self.rule))
        self.verify()
        issued = timezone.now()
        self.request("put", self.update())
        self.assert_groups()
        self.request("put", self.update(self.rule))
        self.assert_groups(self.group.pk)
        self.assert_groups(issued=issued)
        self.verify()
        self.assert_groups(issued=issued)

    def test_only_the_selected_user_changes_in_a_large_group(self):
        self.request("put", self.update(self.rule))
        self.verify()
        owner = ExternalIdentity.objects.create(
            user=self.user, provider_id="main", provider_fingerprint=self.provider.fingerprint, subject="owner",
        )
        assigned = DirectoryUser.objects.create(connection=self.directory, user_name="owner", external_id="second",
                                                identity=owner, linked_user_id=self.user.pk)
        unlinked = DirectoryUser.objects.bulk_create([
            DirectoryUser(connection=self.directory, user_name=f"user-{i}", external_id=f"object-{i}")
            for i in range(120)
        ])
        self.team.members.add(assigned, *unlinked)
        refresh_directory_groups(self.directory, {item.pk for item in [assigned, *unlinked]})
        self.assertEqual(IdentityGroupMatch.objects.count(), 1)
        login = VerifiedIdentity("main", owner.subject, "", frozenset({"login"}), directory_id=assigned.external_id)
        reconcile_identity_groups(
            owner, self.provider, self.registration, login, SsoAuthorizationAttempt(),
            plan=prepare_plan(login, self.provider, owner.user_id), directory_user=assigned,
        )
        self.assertEqual(IdentityGroupMatch.objects.count(), 2)
        issued = timezone.now()
        self.team.members.remove(assigned)
        refresh_directory_groups(self.directory, {assigned.pk})
        self.assert_groups(self.group.pk, issued=issued)
        self.assertFalse(active_group_matches(self.workspace.pk).filter(verification__identity=owner).exists())
        self.assertEqual(WorkspaceMembership.objects.count(), 2)

    def test_mutable_authority_is_rechecked_even_before_reconciliation(self):
        self.request("put", self.update(self.rule))
        self.verify()
        self.assert_groups(self.group.pk)
        for row, change in [
            (self.person, {"active": False}),
            (self.person, {"deleted_at": timezone.now()}),
            (self.person, {"linked_user_id": self.user.pk}),
            (self.team, {"deleted_at": timezone.now()}),
            (self.directory, {"managed": False}),
            (self.registration, {"enabled": False}),
            (IdentityGroupVerification.objects.get(), {"directory_verified": False}),
            (IdentityGroupVerification.objects.get(), {"expires_at": timezone.now() - timedelta(seconds=1)}),
        ]:
            with self.subTest(change=change), transaction.atomic():
                type(row).objects.filter(pk=row.pk).update(**change)
                self.assert_groups()
                transaction.set_rollback(True)
        self.team.members.remove(self.person)
        self.other.members.add(self.person)
        self.assert_groups()
        self.assertTrue(IdentityGroupMatch.objects.exists())

    def test_restricted_library_retains_mapping_and_loses_access_on_removal(self):
        self.request("put", self.update(self.rule))
        self.verify()
        source = Source.objects.create(
            workspace=self.workspace, sourceType="fileTree", createdBy=self.user, name="Library", status="ready",
        )
        SourceGrant.objects.create(workspace=self.workspace, source=source, workspaceGroup=self.group, createdBy=self.user)
        SourceAudience.objects.create(group=IdentityGroup.objects.get(group=self.group), source=source)
        self.assertTrue(can_select_shared_sources(self.member, (source.pk,)))
        pause = IdentityGroupPause.objects.create(workspace=self.workspace, user=self.member.user)
        self.assertFalse(can_select_shared_sources(self.member, (source.pk,)))
        pause.delete()
        self.assertEqual(self.request("post", self.update())["conflicts"],
                         [{"groupId": self.group.pk, "reason": "restricted_source"}])
        self.request("put", self.update(), status=409)
        self.assertTrue(can_select_shared_sources(self.member, (source.pk,)))
        self.team.members.remove(self.person)
        refresh_directory_groups(self.directory, {self.person.pk})
        self.assertFalse(can_select_shared_sources(self.member, (source.pk,)))


class DirectoryGroupConcurrencyTests(DirectoryGroupFixture, TransactionTestCase):
    serialized_rollback = True

    def check_removal(self, *, grant):
        self.request("put", self.update(self.rule))
        if grant:
            self.team.members.remove(self.person)
        self.verify()
        self.assertEqual(IdentityGroupMatch.objects.exists(), not grant)
        backend = Queue()

        def update_group():
            try:
                with transaction.atomic():
                    IdentityProviderRegistration.objects.select_for_update().get(pk=self.directory.pk)
                    directory = DirectoryConnection.objects.select_for_update().get(pk=self.directory.pk)
                    if grant:
                        self.team.members.add(self.person)
                    else:
                        self.team.members.remove(self.person)
                    backend.put(connection.connection.info.backend_pid)
                    refresh_directory_groups(directory, {self.person.pk})
            finally:
                connection.close()

        path = self.prefix + f"/members/{self.member.pk}"
        token = self.browser.get("/api/csrf").json()["csrfToken"]
        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                response = self.browser.delete(path, HTTP_X_CSRFTOKEN=token)
                self.assertEqual(response.status_code, 200, response.content)
                write = pool.submit(update_group)
                pid = backend.get(timeout=10)
                # The directory transaction sees the last committed membership until removal commits.
                deadline = time.monotonic() + 10
                with connection.cursor() as cursor:
                    while time.monotonic() < deadline:
                        if write.done():
                            write.result()
                            self.fail("Directory update did not serialize with membership removal")
                        cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", [pid])
                        if cursor.fetchone()[0]:
                            break
                        time.sleep(0.01)
                    else:
                        self.fail("Directory update never encountered the pending membership removal")
            write.result(timeout=10)
        self.assertEqual(self.team.members.filter(pk=self.person.pk).exists(), grant)
        self.assertFalse(WorkspaceMembership.all_objects.filter(pk=self.member.pk).exists())
        self.assertFalse(IdentityGroupVerification.objects.filter(identity=self.identity).exists())
        self.assert_groups()

    def check_unlink(self, *, remove):
        self.request("put", self.update(self.rule))
        self.verify()
        local = self.local_browser()
        path = self.prefix + f"/members/{self.member.pk}"
        headers = {"HTTP_X_CSRFTOKEN": self.browser.get("/api/csrf").json()["csrfToken"]}

        def change_member():
            try:
                if remove:
                    return self.browser.delete(path, **headers)
                return self.browser.patch(path, {"role": "admin"}, content_type="application/json", **headers)
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool, transaction.atomic():
            # Unlink takes these locks before changing the member's group grants.
            # An administrator updating the membership must not wait for the login account.
            IdentityProviderRegistration.objects.select_for_update().get(pk=self.directory.pk)
            get_user_model().objects.select_for_update().get(pk=self.member.user_id)
            result = pool.submit(change_member).result(timeout=15)
            self.assertEqual(result.status_code, 200, result.content)
            unlink = f"/api/account/external-identities/{self.identity.pk}/unlink"
            response = self.post(unlink, {"currentPassword": self.password}, local)
            self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(ExternalIdentity.objects.filter(pk=self.identity.pk).exists())
        role = WorkspaceMembership.all_objects.filter(pk=self.member.pk).values_list("role", flat=True).first()
        self.assertEqual(role, None if remove else "admin")
        self.assert_groups()

    def test_unlink_does_not_deadlock_removal(self):
        self.check_unlink(remove=True)

    def test_unlink_does_not_deadlock_role_change(self):
        self.check_unlink(remove=False)

    def test_deleted_member_cannot_be_regranted_by_concurrent_group_add(self):
        self.check_removal(grant=True)

    def test_concurrent_group_removal_commits_after_workspace_member_deletion(self):
        self.check_removal(grant=False)


class DirectoryViewMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_profile_grants_survive_upgrade_and_old_view_cannot_discard_revocations(self):
        previous = [("app_core", "0100_scim_directory")]
        current = [("app_core", "0101_directory_group_access")]
        with isolated_migration_database(previous) as db:
            apps = MigrationExecutor(db).loader.project_state(previous).apps

            def records(name):
                return apps.get_model("app_core", name).objects.using(db.alias)

            owner = apps.get_model("auth", "User").objects.using(db.alias).create(username="owner")
            workspace = records("Workspace").create(name="Existing", createdBy_id=owner.pk)
            member = records("WorkspaceMembership").create(workspace=workspace, user_id=owner.pk, role="owner")
            team = records("WorkspaceGroup").create(workspace=workspace, createdBy_id=owner.pk, name="Staff")
            provider = records("IdentityProviderRegistration").create(
                provider_id="campus", protocol="oidc", owner="deployment", fingerprint="a" * 64,
                active_revision="b" * 64,
            )
            revision = records("IdentityProviderRevision").create(provider=provider, revision=provider.active_revision)
            identity = records("ExternalIdentity").create(
                user_id=owner.pk, provider_id=provider.pk, provider_fingerprint=provider.fingerprint, subject="original",
            )
            now = timezone.now()
            verified = records("IdentityGroupVerification").create(
                membership=member, identity=identity, revision=revision, access_revision=provider.access_revision,
                started_at=now, verified_at=now, expires_at=now + timedelta(hours=1),
            )
            rule = records("IdentityGroupRule").create(
                provider=provider, target=records("IdentityGroup").create(group=team),
                conditions={"match": "all", "conditions": [{"attribute": "role", "operator": "exists", "values": []}]},
            )
            records("IdentityGroupMatch").create(verification=verified, rule=rule)

            def check_view(cutoff):
                with db.cursor() as cursor:
                    cursor.execute("SELECT membership_id, group_id, revoked_at FROM app_core_effective_group_membership")
                    self.assertEqual(cursor.fetchall(), [(member.pk, team.pk, cutoff)])

            check_view(None)
            for target in [current, previous, current]:
                MigrationExecutor(db).migrate(target)
                check_view(None)
            records("IdentityGroupRevocation").create(
                provider=provider, group=team, membership=member, revoked_at=now,
            )
            check_view(now)
            with self.assertRaises(IrreversibleError):
                MigrationExecutor(db).migrate(previous)
            check_view(now)
