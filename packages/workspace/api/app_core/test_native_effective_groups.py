"""Exercise the same final SQL decisions for issued model grants and rerank calls."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.db import connection, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from .credentials import encrypt_credential_secret
from .http import internal_model
from .identity import register_provider
from .identity_contract import VerifiedIdentity
from .identity_groups import reconcile_identity_groups, refresh_directory_groups
from .identity_provisioning import subject_digest
from .identity_sync import _disable
from .agent_run_api_credentials import authority_is_current, create_credential
from .migration_testing import isolated_migration_database
from .model_access import run_model_allowed
from .models import (
    AgentRun, DirectoryConnection, DirectoryGroup, DirectoryUser, ExternalIdentity, IdentityGroup,
    IdentityGroupPause, IdentityGroupRule, Installation,
    IdentityGroupVerification, IdentityProviderRegistration, IdentitySubjectState, SessionEvent, SsoAuthorizationAttempt,
    WorkspaceGroup, WorkspaceMaterialRanking, WorkspaceMembership, WorkspaceModelAccess,
)
from .sso_config import provider_for
from .test_material_rerank_authority import SQL as RERANK_SQL
from .test_native_model_grant import NativeGrantFixture
from .testing import leased_subagent_job_fixture


@override_settings(SSO_PROVIDERS=[{
    "providerId": "campus", "displayName": "Campus", "protocol": "cas", "casVersion": "3.0",
    "serverUrl": "https://example.test/cas/", "allowedAttributes": ["role"],
}])
class NativeEffectiveGroupTests(NativeGrantFixture):
    def setUp(self):
        super().setUp()
        self.source = provider_for("campus").source
        register_provider(self.source)
        self.registration = IdentityProviderRegistration.objects.get(pk="campus")
        self.identity = ExternalIdentity.objects.create(
            user=self.user, provider_id="campus", provider_fingerprint=self.source.fingerprint,
            provider_name="Campus", subject="teacher", display_name="Teacher",
        )
        self.staff = self.managed_group("staff")
        self.managed_group("students")
        self.policy = WorkspaceModelAccess.objects.get(workspace=self.workspace, family_id=self.model.familyId)
        self.policy.chat_all_members = False
        self.policy.save(update_fields=["chat_all_members"])
        self.policy.chat_groups.add(self.staff)
        self.child = leased_subagent_job_fixture(self.run)
        AgentRun.objects.filter(pk=self.run.pk).update(status="running")
        self.ranking = WorkspaceMaterialRanking.objects.create(
            workspace=self.workspace, enabled=True, providerId="rank", model="rank-model",
            endpoint="https://rank.example.test", encryptedSecret=encrypt_credential_secret("synthetic"),
        )
        self.call = SessionEvent.objects.create(
            eventId="search", workspace=self.workspace, session=self.run.session, agent_run=self.run,
            sequence=1, agent_run_sequence=1, projects_to_agent_run_stream=True, createdAtMs=1,
            payload={"type": "tool_call", "turnId": self.run.turn_id, "payload": {
                "callId": "ranking", "providerId": "workspace.materials", "toolName": "search_materials",
                "normalizedInput": {"query": "fixture"},
            }},
        )

    def managed_group(self, role):
        group = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name=role)
        IdentityGroupRule.objects.create(
            target=IdentityGroup.objects.create(group=group, exclusive_set="role"), provider=self.registration,
            conditions={"match": "all", "conditions": [
                {"attribute": "role", "operator": "contains", "values": [role]},
            ]},
        )
        return group

    @transaction.atomic
    def verify(self, *roles):
        principal = VerifiedIdentity(
            "campus", self.identity.subject, "Teacher", frozenset({"login"}),
            attributes=(("role", roles),) if roles else (),
        )
        reconcile_identity_groups(self.identity, self.source, self.registration, principal, SsoAuthorizationAttempt())

    def assert_dispatch(self, allowed):
        self.assertEqual(run_model_allowed(self.run), allowed)
        request = self.grant_request()
        values = [request[field] for field in internal_model.NATIVE_MODEL_GRANT_FIELDS]
        with connection.cursor() as cursor:
            for job in ((None, None), (self.child["subagentJobId"], self.child["subagentLeaseOwner"])):
                cursor.execute(internal_model.NATIVE_MODEL_AUTHORITY_SQL, [*values, *job])
                self.assertEqual(cursor.fetchone() is not None, allowed)
            cursor.execute(RERANK_SQL, [
                "run", self.workspace.pk, self.run.membership_ref, self.run.pk, self.ranking.revision,
                self.ranking.providerId, self.ranking.endpoint, self.ranking.model, None, None, None, None,
                self.authorization.digest, self.lease_owner, None, None, self.call.pk,
            ])
            self.assertEqual(cursor.fetchone()[0], allowed)

    def test_role_changes_recheck_already_admitted_calls_without_manual_fallback(self):
        self.verify("staff")
        self.assert_dispatch(True)
        self.assertEqual(self.grant(**self.child).status_code, 200)
        # A stale manual assignment must never supply an identity-managed membership.
        self.staff.members.add(self.run.membership_ref)
        self.verify("staff", "students")
        self.assert_dispatch(False)
        self.verify("students")
        self.assert_dispatch(False)
        with patch.object(internal_model, "_seal_native_model_grant") as seal:
            self.assertEqual(self.grant(**self.child).status_code, 409)
            seal.assert_not_called()
        self.verify("staff")
        self.assert_dispatch(False)
        manual = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name="project")
        self.policy.chat_groups.add(manual)
        manual.members.add(self.run.membership_ref)
        self.assert_dispatch(True)

    def test_pause_expiration_and_registration_changes_block_dispatch(self):
        self.verify("staff")
        self.assert_dispatch(True)
        pause = IdentityGroupPause.objects.create(workspace=self.workspace, user=self.user)
        self.assert_dispatch(False)
        pause.delete()
        self.assert_dispatch(True)
        for row, change in [
            (self.registration, {"access_revision": self.registration.access_revision + 1}),
            (self.registration, {"active_revision": ""}),
            (self.registration, {"enabled": False}),
            (self.identity, {"provider_fingerprint": "0" * 64}),
            (IdentityGroupVerification.objects.get(identity=self.identity), {"expires_at": timezone.now()}),
        ]:
            with self.subTest(change=change), transaction.atomic():
                type(row).objects.filter(pk=row.pk).update(**change)
                self.assert_dispatch(False)
                transaction.set_rollback(True)

    def test_stop_and_reverification_do_not_restore_old_automatic_grants(self):
        member = WorkspaceMembership.objects.get(pk=self.run.membership_ref)
        member.role = "admin"
        member.save(update_fields=["role"])
        self.verify("staff")
        credential, _ = create_credential(self.user, self.workspace.pk, self.model.pk, name="Service")
        self.assertTrue(authority_is_current(credential))
        self.assert_dispatch(True)
        with transaction.atomic():
            _disable(self.identity, timezone.now())
        self.verify("staff")
        self.assertTrue(WorkspaceMembership.objects.filter(pk=member.pk, revoked_at__isnull=True).exists())
        self.assert_dispatch(False)
        self.assertFalse(authority_is_current(credential))
        fresh, _ = create_credential(self.user, self.workspace.pk, self.model.pk, name="New service")
        self.assertTrue(authority_is_current(fresh))
        independent = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name="team")
        self.policy.chat_groups.add(independent)
        independent.members.add(member)
        self.assert_dispatch(True)
        self.assertTrue(authority_is_current(credential))

    def start_directory_access(self):
        self.enterContext(self.settings(SSO_PROVIDERS=[*settings.SSO_PROVIDERS, {
            "providerId": "directory", "displayName": "Directory", "protocol": "oidc",
            "issuer": "https://directory.example.test", "clientId": "directory", "clientSecret": "fixture",
        }]))
        provider = provider_for("directory").source
        register_provider(provider)
        directory = DirectoryConnection.objects.create(provider_id=provider.provider_id, managed=True)
        team = DirectoryGroup.objects.create(connection=directory, display_name="Faculty")
        IdentityGroupRule.objects.create(
            target=self.staff.identity_group, provider=directory.provider, directory_group=team, conditions={},
        )
        WorkspaceMembership.objects.filter(pk=self.run.membership_ref).update(role="admin")
        person = self.verify_directory_subject(team, "first")
        credential, _ = create_credential(self.user, self.workspace.pk, self.model.pk, name="Service")
        self.assertTrue(authority_is_current(credential))
        self.assert_dispatch(True)
        return team, person, credential

    @transaction.atomic
    def verify_directory_subject(self, team, subject):
        provider = provider_for(team.connection_id).source
        registration = IdentityProviderRegistration.objects.select_for_update().get(pk=provider.provider_id)
        identity = ExternalIdentity.objects.create(
            user=self.user, provider_id=provider.provider_id, provider_fingerprint=provider.fingerprint, subject=subject,
        )
        person = DirectoryUser.objects.create(
            identity=identity, linked_user_id=self.user.pk, connection=team.connection, user_name=subject,
            external_id="object-" + subject, subject_digest=subject_digest(provider.provider_id, subject),
        )
        team.members.add(person)
        principal = VerifiedIdentity(provider.provider_id, identity.subject, "", frozenset({"login"}),
                                     directory_id=person.external_id)
        reconcile_identity_groups(identity, provider, registration, principal, SsoAuthorizationAttempt(),
                                  directory_user=person)
        return person

    def test_switching_directory_subjects_does_not_reauthorize_an_earlier_job_or_credential(self):
        team, person, credential = self.start_directory_access()
        # This member was invited independently. Only the directory grant should be revoked.
        password = "fixture-only-unlink"
        self.user.set_password(password)
        self.user.save(update_fields=["password"])
        Installation.objects.update_or_create(
            pk=1, defaults={"status": "complete", "admin_id": self.user.pk, "workspace_id": self.workspace.pk},
        )
        self.client.force_login(self.user)
        response = self.client.post(
            f"/api/account/external-identities/{person.identity_id}/unlink",
            {"currentPassword": password}, content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(WorkspaceMembership.objects.filter(pk=self.run.membership_ref, revoked_at__isnull=True).exists())
        self.assert_dispatch(False)
        self.verify_directory_subject(team, "second")
        self.assert_dispatch(False)
        self.assertFalse(authority_is_current(credential))
        fresh, _ = create_credential(self.user, self.workspace.pk, self.model.pk, name="New service")
        self.assertTrue(authority_is_current(fresh))
        # The same group can independently be granted by another provider.
        self.verify("staff")
        self.assert_dispatch(True)
        self.assertTrue(authority_is_current(credential))

    def test_directory_revocation_reaches_dispatch_at_commit_and_rejoin_requires_fresh_authority(self):
        team, person, credential = self.start_directory_access()
        directory = team.connection

        def dispatch_from_another_connection():
            try:
                self.assert_dispatch(True)
            finally:
                connection.close()

        with transaction.atomic():
            IdentityProviderRegistration.objects.select_for_update().get(pk=directory.pk)
            team.members.remove(person)
            refresh_directory_groups(directory, {person.pk})
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(dispatch_from_another_connection).result(timeout=20)
        self.assert_dispatch(False)
        self.assertFalse(authority_is_current(credential))
        with transaction.atomic():
            team.members.add(person)
            refresh_directory_groups(directory, {person.pk})
        self.assert_dispatch(False)
        self.assertFalse(authority_is_current(credential))
        fresh, _ = create_credential(self.user, self.workspace.pk, self.model.pk, name="New service")
        self.assertTrue(authority_is_current(fresh))

    def test_relinking_a_restored_subject_cannot_reauthorize_a_queued_job(self):
        self.verify("staff")
        self.assert_dispatch(True)
        subject = self.identity.subject
        with transaction.atomic():
            _disable(self.identity, timezone.now())
            self.identity.delete()
        self.assertFalse(IdentityGroupVerification.objects.exists())
        restored = timezone.now()
        IdentitySubjectState.objects.create(
            provider=self.registration, subject_digest=subject_digest("campus", subject),
            observed_at=restored, enabled=True, changed_at=restored,
        )
        self.identity = ExternalIdentity.objects.create(
            user=self.user, provider_id="campus", provider_fingerprint=self.source.fingerprint,
            provider_name="Campus", subject=subject, display_name="Teacher",
        )
        self.verify("staff")
        self.assertEqual(IdentityGroupVerification.objects.get().revoked_at, restored)
        self.assert_dispatch(False)

    def test_reinstatement_does_not_revive_previously_admitted_calls(self):
        self.verify("staff")
        self.assert_dispatch(True)
        members = WorkspaceMembership.all_objects.filter(pk=self.run.membership_ref)
        members.update(suspended_at=timezone.now())
        self.assert_dispatch(False)
        members.update(suspended_at=None, revoked_at=self.run.createdAt)
        self.assert_dispatch(False)
        members.update(revoked_at=self.run.createdAt - timedelta(seconds=1))
        self.assert_dispatch(True)


class EffectiveGroupUpgradeTests(TransactionTestCase):
    serialized_rollback = True

    def test_view_preserves_stored_links_but_ignores_managed_manual_members(self):
        previous = [("app_core", "0097_federated_sign_in_exchange"), ("app_core", "0093_chat_source_switch")]
        current = [("app_core", "0099_effective_group_membership")]
        with isolated_migration_database(previous) as db:
            executor = MigrationExecutor(db)
            apps = executor.loader.project_state(previous).apps

            def records(name):
                return apps.get_model("app_core", name).objects.using(db.alias)

            owner = apps.get_model("auth", "User").objects.using(db.alias).create(username="owner")
            workspace = records("Workspace").create(name="Existing", createdBy_id=owner.pk)
            member = records("WorkspaceMembership").create(workspace=workspace, user_id=owner.pk, role="owner")
            groups = records("WorkspaceGroup")
            manual, managed = [
                groups.create(workspace=workspace, createdBy_id=owner.pk, name=name)
                for name in ("project", "staff")
            ]
            for group in (manual, managed):
                group.members.add(member)
            records("IdentityGroup").create(group=managed)
            provider = records("IdentityProviderRegistration").create(
                provider_id="campus", protocol="cas", owner="database", fingerprint="a" * 64)
            revision = records("IdentityProviderRevision").create(provider=provider, revision="b" * 64)
            records("IdentityProviderConfiguration").create(provider=provider, revision=revision, configuration={})
            refs = []
            for label in ("original", "reinvited"):
                user = apps.get_model("auth", "User").objects.using(db.alias).create(username=label)
                identity = records("ExternalIdentity").create(
                    user_id=user.pk, provider_id="campus", subject=label, provider_fingerprint=provider.fingerprint)
                original = records("WorkspaceMembership").create(user_id=user.pk, workspace=workspace)
                records("IdentityAuditEvent").create(
                    action="account_provisioned", outcome="success", provider_id="campus",
                    identity_id=identity.pk, user_id=user.pk, workspace_id=workspace.pk)
                if label == "reinvited":
                    original.delete(using=db.alias)
                    original = records("WorkspaceMembership").create(user_id=user.pk, workspace=workspace)
                refs.append((original.pk, identity.pk if label == "original" else ""))
            executor.migrate(current)
            apps = executor.loader.project_state(current).apps
            for pk, expected in refs:
                self.assertEqual(records("WorkspaceMembership").get(pk=pk).provisioned_by, expected)
            self.assertEqual(records("IdentityProviderRegistration").get(pk="campus").active_revision, revision.pk)
            with db.cursor() as cursor:
                cursor.execute("SELECT workspace_id, membership_id, group_id FROM app_core_effective_group_membership")
                self.assertEqual(cursor.fetchall(), [(workspace.pk, member.pk, manual.pk)])
            self.assertEqual(managed.members.get().pk, member.pk)

            # A verified profile and an independent manual grant already exist before the cutoff table.
            now = timezone.now()
            original_pk, identity_pk = refs[0]
            verification = records("IdentityGroupVerification").create(
                membership_id=original_pk, identity_id=identity_pk, revision_id=revision.pk,
                access_revision=provider.access_revision, started_at=now, verified_at=now,
                expires_at=now + timedelta(hours=1), revoked_at=now - timedelta(seconds=1),
            )
            rule = records("IdentityGroupRule").create(
                provider_id=provider.pk, target_id=managed.pk,
                conditions={"match": "all", "conditions": [{"attribute": "role", "operator": "exists", "values": []}]},
            )
            records("IdentityGroupMatch").create(verification=verification, rule=rule)

            def check_view(cutoff):
                with db.cursor() as cursor:
                    cursor.execute("SELECT membership_id, group_id, revoked_at FROM app_core_effective_group_membership")
                    expected = [(member.pk, manual.pk, None), (original_pk, managed.pk, cutoff)]
                    self.assertCountEqual(cursor.fetchall(), expected)

            check_view(verification.revoked_at)
            target = [("app_core", "0101_directory_group_access")]
            apps = MigrationExecutor(db).migrate(target).apps
            check_view(verification.revoked_at)
            records("IdentityGroupRevocation").create(
                provider_id=provider.pk, membership_id=original_pk, group_id=managed.pk, revoked_at=now,
            )
            MigrationExecutor(db).migrate(target)
            check_view(now)
            with self.assertRaises(IrreversibleError):
                MigrationExecutor(db).migrate(current)
            check_view(now)
