"""Lifecycle changes affect real login, group and session records at the next use."""
from datetime import timedelta
from uuid import uuid4

from django.test import TestCase, override_settings
from django.utils import timezone
from pydantic import ValidationError

from .identity_contract import SsoRejected
from .identity_groups import active_group_matches
from .identity_sync import PersonnelBatch, reconcile_people
from .model_access import authorized_models
from .identity_group_fixtures import create_group_rule
from .models import (
    ExternalIdentity, IdentityAuditEvent, IdentityGroup, IdentityGroupPause,
    IdentityGroupVerification, IdentitySubjectState, IdentitySyncReceipt, ModelConfig, ModelProvider,
    Source, SourceAudience, SourceGrant, Workspace, WorkspaceGroup, WorkspaceMembership, WorkspaceModelAccess,
)
from .test_identity_provisioning import ProvisioningFlow
from .test_managed_identity_providers import ORIGIN
from .workspace_access import readable_sources_for_memberships


@override_settings(WEB_ORIGIN=ORIGIN)
class LifecycleTests(ProvisioningFlow, TestCase):
    def setUp(self):
        super().setUp()
        self.version = self.enable(allowedAttributes=["roles"])
        self.server.claims = {"roles": ["student"]}
        self.student = self.rule("student")
        self.staff = self.rule("staff")
        self.guest = self.sign_in()
        self.identity = ExternalIdentity.objects.get()
        self.member = WorkspaceMembership.objects.get(user_id=self.identity.user_id)

    def rule(self, label):
        group = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name=label)
        target = IdentityGroup.objects.create(group=group, exclusive_set="category")
        create_group_rule(
            target=target, provider_id="campus", conditions={"match": "all", "conditions": [
                {"attribute": "roles", "operator": "contains", "values": [label]},
            ]},
        )
        return group

    def batch(self, enabled=True, **changes):
        values = {
            "requestId": uuid4(), "providerId": "campus", "observedAt": timezone.now(), "kind": "delta",
            "people": [{"subject": self.identity.subject, "enabled": enabled}],
        }
        return PersonnelBatch.model_validate({**values, **changes})

    def update(self, attributes, **changes):
        return self.batch(people=[{"subject": self.identity.subject, "enabled": True,
                                   "attributes": attributes}], **changes)

    def groups(self):
        return list(active_group_matches(self.workspace.pk).values_list("rule__target_id", flat=True))

    def test_role_change_without_login_pause_and_missing_claim(self):
        self.assertEqual(self.groups(), [self.student.pk])
        original_login = self.identity.last_login_at
        pause = IdentityGroupPause.objects.create(workspace=self.workspace, user_id=self.identity.user_id)
        batch = self.update({"roles": ["staff"]})
        applied = reconcile_people(batch, apply=True)
        self.assertEqual(applied["status"], "completed")
        self.assertEqual(self.groups(), [])
        pause.delete()
        self.assertEqual(self.groups(), [self.staff.pk])
        self.assertEqual(self.guest.get("/api/me").status_code, 200)
        self.identity.refresh_from_db()
        self.assertEqual(self.identity.last_login_at, original_login)
        reconcile_people(self.update({}), apply=True)
        self.assertEqual(self.groups(), [])
        self.assertEqual(reconcile_people(batch, apply=True), applied)
        self.assertEqual(self.groups(), [])
        self.assertEqual(IdentitySyncReceipt.objects.count(), 2)

    def test_rejoining_staff_requires_fresh_model_and_library_authority(self):
        provider = ModelProvider.objects.create(
            workspace=self.workspace, displayName="Fixture", api="openai-responses", apiBase="https://models.test/v1",
        )
        model = ModelConfig.objects.create(provider=provider)
        policy = WorkspaceModelAccess.objects.get(workspace=self.workspace, family_id=model.familyId)
        policy.chat_all_members = False
        policy.save(update_fields=["chat_all_members"])
        policy.chat_groups.add(self.staff)
        manual = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name="Project")
        manual.members.add(self.member)

        def library(group):
            source = Source.objects.create(
                workspace=self.workspace, createdBy=self.user, sourceType="fileTree", name=group.name, status="ready",
            )
            SourceGrant.objects.create(workspace=self.workspace, source=source, workspaceGroup=group, createdBy=self.user)
            return source

        staff = library(self.staff)
        SourceAudience.objects.create(group=self.staff.identity_group, source=staff)
        project = library(manual)
        members = WorkspaceMembership.objects.filter(pk=self.member.pk)

        def check(issued, allowed):
            models = authorized_models(
                self.workspace.pk, self.member.user_id, membership_ref=self.member.pk, run_created_at=issued,
            )
            self.assertEqual(models.filter(pk=model.pk).exists(), allowed)
            sources = readable_sources_for_memberships(self.workspace.pk, members, issued_at=issued)
            expected = {staff.pk, project.pk} if allowed else {project.pk}
            self.assertEqual(set(sources.values_list("pk", flat=True)), expected)

        reconcile_people(self.update({"roles": ["staff"]}), apply=True)
        for _ in range(2):
            issued = timezone.now()
            check(issued, True)
            reconcile_people(self.update({"roles": ["student"]}), apply=True)
            check(issued, False)
            reconcile_people(self.update({"roles": ["staff"]}), apply=True)
            check(issued, False)
            check(timezone.now(), True)

    def test_disable_is_scoped_and_old_callbacks_do_not_revive(self):
        independent = Workspace.objects.create(name="Independent", createdBy=self.user)
        other = WorkspaceMembership.objects.create(user_id=self.member.user_id, workspace=independent)
        self.assertEqual(self.member.provisioned_by, self.identity.pk)
        manual = WorkspaceGroup.objects.create(name="Manual", workspace=self.workspace, createdBy=self.user)
        manual.members.add(self.member)
        pending, callback = self.begin()
        reconcile_people(self.batch(False), apply=True)
        self.assertFalse(WorkspaceMembership.objects.filter(pk=self.member.pk).exists())
        self.assertTrue(WorkspaceMembership.objects.filter(pk=other.pk).exists())
        self.assertEqual(self.guest.get("/api/me").status_code, 401)
        self.sign_in("/login?ssoError=sso_account_unavailable")
        self.assertEqual(self.groups(), [])
        reconcile_people(self.batch(), apply=True)
        self.assertEqual(pending.get(callback)["Location"], ORIGIN + "/login?ssoError=sso_state_invalid")
        self.assertTrue(manual.members.filter(pk=self.member.pk).exists())
        self.assertIsNotNone(WorkspaceMembership.objects.get(pk=self.member.pk).revoked_at)
        self.assertEqual(self.groups(), [])
        self.sign_in()
        self.assertEqual(self.groups(), [self.student.pk])

    def test_incomplete_data_never_renews_or_assumes_absence_but_explicit_disable_wins(self):
        before = IdentityGroupVerification.objects.get().expires_at
        reconcile_people(self.batch(kind="partial", people=[]), apply=True)
        reconcile_people(self.update({"roles": ["staff"]}, kind="partial"), apply=True)
        self.assertEqual(IdentityGroupVerification.objects.get().expires_at, before)
        self.assertEqual(self.groups(), [self.student.pk])
        reconcile_people(self.batch(False, kind="partial"), apply=True)
        self.assertEqual(self.groups(), [])
        self.assertEqual(self.guest.get("/api/me").status_code, 401)

    def test_snapshot_needs_matching_preview_and_does_not_override_later_delta(self):
        batch = self.batch(kind="snapshot", people=[])
        preview = reconcile_people(batch)
        self.assertEqual(preview["counts"]["suspend"], 1)
        self.assertFalse(IdentitySubjectState.objects.exists())
        self.assertFalse(IdentitySyncReceipt.objects.exists())
        self.assertEqual(self.groups(), [self.student.pk])
        for value in (None, "invalid"):
            with self.assertRaisesRegex(SsoRejected, "identity_sync_preview_changed"):
                reconcile_people(batch, apply=True, confirmation=value)
        reconcile_people(self.update({"roles": ["staff"]}), apply=True)
        with self.assertRaisesRegex(SsoRejected, "identity_sync_preview_changed"):
            reconcile_people(batch, apply=True, confirmation=preview["confirmation"])
        self.assertEqual(self.groups(), [self.staff.pk])
        new = self.batch(kind="snapshot", people=[])
        result = reconcile_people(new, apply=True, confirmation=reconcile_people(new)["confirmation"])
        self.assertEqual(result["counts"]["suspend"], 1)
        self.assertEqual(self.guest.get("/api/me").status_code, 401)
        self.assertEqual(reconcile_people(new, apply=True), result)

    def test_out_of_order_replay_conflict_and_redaction(self):
        early = self.batch()
        late = self.batch(False)
        reconcile_people(late, apply=True)
        self.assertEqual(reconcile_people(early, apply=True)["counts"]["ignored"], 1)
        with self.assertRaisesRegex(SsoRejected, "identity_sync_conflict"):
            reconcile_people(self.batch(requestId=late.request_id), apply=True)
        self.sign_in("/login?ssoError=sso_account_unavailable")
        subject = "sensitive-not-linked"
        update = self.batch(people=[{"subject": subject, "enabled": False}])
        result = reconcile_people(update, apply=True)
        self.assertEqual(ExternalIdentity.objects.count(), 1)
        for record in (result, list(IdentitySyncReceipt.objects.values()), list(IdentitySubjectState.objects.values()),
                       list(IdentityAuditEvent.objects.filter(request_id=update.request_id).values())):
            self.assertNotIn(subject, str(record))

    def test_first_active_record_does_not_cancel_login_and_disable_wins_ties(self):
        browser, callback = self.begin()
        now = timezone.now()
        reconcile_people(self.batch(observedAt=now), apply=True)
        self.assertEqual(browser.get(callback)["Location"], ORIGIN + "/workspaces")
        missing = self.batch(kind="snapshot", people=[], observedAt=now)
        preview = reconcile_people(missing)
        self.assertEqual(preview["counts"]["suspend"], 0)
        reconcile_people(missing, apply=True, confirmation=preview["confirmation"])
        self.assertTrue(IdentitySubjectState.objects.get().enabled)
        reconcile_people(self.batch(False, observedAt=now), apply=True)
        reconcile_people(self.batch(observedAt=now), apply=True)
        self.assertFalse(IdentitySubjectState.objects.get().enabled)
        self.assertEqual(browser.get("/api/me").status_code, 401)

    def test_late_and_invalid_updates_do_not_renew_or_partially_apply(self):
        for batch in (
            self.batch(observedAt=timezone.now() + timedelta(minutes=5)),
            self.batch(kind="snapshot", people=[], observedAt=timezone.now() - timedelta(days=8)),
            self.update({"roles": ["student"]}, observedAt=timezone.now() - timedelta(days=8)),
            self.batch(people=[{"subject": self.identity.subject, "enabled": False},
                               {"subject": "second", "enabled": True, "attributes": {"forbidden": "private"}}]),
        ):
            with self.assertRaises(SsoRejected) as result:
                reconcile_people(batch, apply=True)
            event = IdentityAuditEvent.objects.get(request_id=batch.request_id)
            self.assertEqual((event.action, event.outcome, event.reason_code),
                             ("identity_sync_failed", "rejected", result.exception.code))
            self.assertNotIn("private", str(vars(event)))
        self.assertFalse(IdentitySyncReceipt.objects.exists())
        self.assertEqual(self.groups(), [self.student.pk])
        for changes in ({"people": [{"subject": "x", "enabled": True}] * 2},
                        {"people": [{"subject": "x", "enabled": "false"}]},
                        {"unexpected": True}, {"provider_id": "other"}):
            with self.assertRaises(ValidationError):
                self.batch(**changes)
