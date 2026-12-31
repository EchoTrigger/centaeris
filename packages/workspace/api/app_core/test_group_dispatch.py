"""Recheck identity-managed access at the Worker's credential boundary."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import json
from threading import Event
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from .chat_children import _claim, child_tool
from .chat_dispatch import ChatDispatch
from .identity import register_provider
from .identity_contract import VerifiedIdentity
from .identity_group_fixtures import published_rule
from .identity_group_lifecycle import activate_rule, deactivate_rule, revoke_assignments
from .identity_group_plan import prepare_plan
from .identity_groups import reconcile_identity_groups, refresh_directory_groups
from .identity_provisioning import subject_digest
from .identity_sync import _disable
from .model_access import run_model_allowed
from .models import (
    DirectoryConnection, DirectoryGroup, DirectoryUser, ExternalIdentity, IdentityGroup,
    IdentityGroupPause, Installation, IdentityGroupVerification,
    IdentityProviderRegistration, IdentitySubjectState, SsoAuthorizationAttempt,
    WorkspaceGroup, WorkspaceMembership, WorkspaceModelAccess,
)
from .sso_config import provider_for
from .test_quota_dispatch import create_model
from .test_workspace_run_lease import WebRunFixture
from .workspace_run_lease import claim_workspace_run, WorkspaceLeaseLost


@override_settings(SSO_PROVIDERS=[{
    "providerId": "campus", "displayName": "Campus", "protocol": "cas", "casVersion": "3.0",
    "serverUrl": "https://example.test/cas/", "allowedAttributes": ["role"],
}])
class GroupDispatchTests(WebRunFixture, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        self.model = create_model(self.workspace)
        self.run = self.submit()
        self.lease = claim_workspace_run(self.run.pk)
        self.assertIsNotNone(self.lease)
        self.admitted = ChatDispatch(self.lease)
        self.assertNotIn("apiKey", self.admitted.start(tools=True))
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

    def managed_group(self, role):
        group = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name=role)
        published_rule(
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
        reconcile_identity_groups(
            self.identity, self.source, self.registration, principal, SsoAuthorizationAttempt(),
            plan=prepare_plan(principal, self.source, self.identity.user_id),
        )

    def assert_dispatch(self, allowed):
        self.assertEqual(run_model_allowed(self.run), allowed)
        dispatch = ChatDispatch(self.lease)
        if allowed:
            self.assertNotIn("apiKey", dispatch.start(tools=True))
            return
        with patch("app_core.chat_dispatch.decrypt_credential_secret") as decrypt:
            with self.assertRaises(WorkspaceLeaseLost):
                dispatch.start(tools=True)
            with self.assertRaises(WorkspaceLeaseLost):
                self.admitted.reserve("a" * 64)
            decrypt.assert_not_called()

    def test_deactivation_retains_dispatch_until_revoke_and_regrant_cannot_revive_the_job(self):
        admin = get_user_model().objects.create_user(username="policy-admin")
        WorkspaceMembership.objects.create(workspace=self.workspace, user=admin, role="admin")
        rule = self.staff.identity_group.rules.get().definition
        self.verify("staff")
        self.assert_dispatch(True)
        deactivate_rule(admin, self.workspace.pk, rule.pk)
        self.assert_dispatch(True)
        revoke_assignments(admin, self.workspace.pk, rule.pk)
        self.assert_dispatch(False)
        activate_rule(admin, self.workspace.pk, rule.pk)
        self.verify("staff")
        self.assertTrue(rule.rules.get().matches.exists())
        self.assert_dispatch(False)

    def test_permitted_group_can_obtain_the_credential_only_at_send(self):
        self.verify("staff")
        self.assertEqual(self.admitted.reserve("a" * 64), {"apiKey": "synthetic"})
        self.admitted.receive({"op": "settle", "status": "not_sent", "usage": None,
                               "error": "provider_unavailable"})

    def test_role_changes_recheck_already_admitted_calls_without_manual_fallback(self):
        self.verify("staff")
        self.assert_dispatch(True)
        ChatDispatch(self.lease).start(tools=True)
        reply = json.loads(child_tool(self.lease, "task", "spawn_agent",
                                      {"description": "Review", "prompt": "Summarize"}))
        self.assertTrue(reply)
        child = _claim()
        self.assertIsNotNone(child)
        self.assertNotIn("apiKey", child.start(True))
        self.staff.members.add(self.run.membership_ref)
        self.verify("staff", "students")
        self.assert_dispatch(False)
        self.verify("students")
        self.assert_dispatch(False)
        with self.assertRaises(WorkspaceLeaseLost):
            child.receive({"op": "reserve", "fingerprint": "b" * 64})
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
        self.assert_dispatch(True)
        with transaction.atomic():
            _disable(self.identity, timezone.now())
        self.verify("staff")
        self.assertTrue(WorkspaceMembership.objects.filter(pk=member.pk, revoked_at__isnull=True).exists())
        self.assert_dispatch(False)
        independent = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name="team")
        self.policy.chat_groups.add(independent)
        independent.members.add(member)
        self.assert_dispatch(True)

    def start_directory_access(self):
        self.enterContext(self.settings(SSO_PROVIDERS=[*settings.SSO_PROVIDERS, {
            "providerId": "directory", "displayName": "Directory", "protocol": "oidc",
            "issuer": "https://directory.example.test", "clientId": "directory", "clientSecret": "fixture",
        }]))
        provider = provider_for("directory").source
        register_provider(provider)
        directory = DirectoryConnection.objects.create(provider_id=provider.provider_id, managed=True)
        team = DirectoryGroup.objects.create(connection=directory, display_name="Faculty")
        published_rule(
            target=self.staff.identity_group, provider=directory.provider, directory_group=team, conditions={},
        )
        WorkspaceMembership.objects.filter(pk=self.run.membership_ref).update(role="admin")
        person = self.verify_directory_subject(team, "first")
        self.assert_dispatch(True)
        return team, person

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
        reconcile_identity_groups(
            identity, provider, registration, principal, SsoAuthorizationAttempt(),
            plan=prepare_plan(principal, provider, identity.user_id), directory_user=person,
        )
        return person

    def test_switching_directory_subjects_does_not_reauthorize_an_earlier_job(self):
        team, person = self.start_directory_access()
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
        # The same group can independently be granted by another provider.
        self.verify("staff")
        self.assert_dispatch(True)

    def test_directory_revocation_reaches_dispatch_at_commit_and_rejoin_requires_fresh_authority(self):
        team, person = self.start_directory_access()
        directory = team.connection
        observed = Event()
        committed = Event()

        def dispatch_from_another_connection():
            try:
                self.assertTrue(run_model_allowed(self.run))
                observed.set()
                self.assertTrue(committed.wait(10))
                self.assert_dispatch(False)
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                IdentityProviderRegistration.objects.select_for_update().get(pk=directory.pk)
                team.members.remove(person)
                refresh_directory_groups(directory, {person.pk})
                future = pool.submit(dispatch_from_another_connection)
                self.assertTrue(observed.wait(5))
            committed.set()
            future.result(timeout=20)
        self.assert_dispatch(False)
        with transaction.atomic():
            team.members.add(person)
            refresh_directory_groups(directory, {person.pk})
        self.assert_dispatch(False)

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
