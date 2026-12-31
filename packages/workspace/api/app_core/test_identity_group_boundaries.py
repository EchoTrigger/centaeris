"""Exercise authority changes with issued work and real administration endpoints."""
from datetime import timedelta

from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from .http.model_access_schema import Audience
from .identity_contract import VerifiedIdentity
from .identity_group_lifecycle import activate_rule, deactivate_rule, delete_rule
from .identity_group_plan import prepare_plan
from .identity_groups import reconcile_identity_groups
from .model_access_admin import AccessError, validate_audience
from .models import (
    IdentityGroupMatch, IdentityGroupRevocation, IdentityGroupVerification, Source, SourceGrant,
    SsoAuthorizationAttempt, WorkspaceGroup,
)
from .test_identity_group_lifecycle import PublicationFixture


class PublicationBoundaryTests(PublicationFixture, TestCase):
    def late_callback(self, attempt, user):
        principal = VerifiedIdentity(
            "main", self.identity.subject, "", frozenset({"login"}),
            attributes=(("user", user),), directory_id=self.person.external_id,
        )
        plan = prepare_plan(principal, self.provider, self.identity.user_id)
        with transaction.atomic():
            reconcile_identity_groups(
                self.identity, self.provider, self.registration, principal, attempt,
                directory_user=self.person, plan=plan,
            )

    def test_a_late_miss_still_withdraws_the_original_unchanged_target(self):
        active = self.change(activate_rule, self.save(self.basic))
        self.verify(("user", "00000001"))
        self.assert_groups(self.group.pk)
        attempt = SsoAuthorizationAttempt()
        draft = self.change(deactivate_rule, active)
        changed = self.save({**self.basic, "groupIds": [self.group.pk, self.second.pk]}, draft)
        self.change(activate_rule, changed)
        self.late_callback(attempt, "000000001")
        self.assert_groups()
        self.assertEqual(IdentityGroupRevocation.objects.get().group_id, self.group.pk)

    def test_a_callback_started_before_publication_cannot_extend_a_new_directory_grant(self):
        self.verify()
        attempt = SsoAuthorizationAttempt()
        active = self.change(activate_rule, self.save(self.directory_draft))
        evidence = IdentityGroupMatch.objects.get()
        self.late_callback(attempt, "00000001")
        self.assert_groups(self.group.pk)
        row = IdentityGroupMatch.objects.get(rule__definition=active)
        self.assertEqual((row.valid_until, row.evidence_started_at), (evidence.valid_until, evidence.evidence_started_at))

    def test_shorter_shared_deadline_is_not_lost_when_another_observation_extends_it(self):
        active = self.change(activate_rule, self.save(self.basic))
        self.verify(("user", "00000001"))
        self.change(deactivate_rule, active)
        shorter = timezone.now() + timedelta(seconds=25)
        IdentityGroupVerification.objects.update(expires_at=shorter)
        self.verify(("user", "00000001"))
        self.assertEqual(IdentityGroupMatch.objects.get().valid_until, shorter)
        self.assert_groups(self.group.pk)
        expired = timezone.now() - timedelta(seconds=1)
        IdentityGroupVerification.objects.update(expires_at=expired)
        self.verify(("user", "00000001"))
        self.assert_groups()
        self.assertFalse(IdentityGroupMatch.objects.exists())
        self.assertEqual(IdentityGroupRevocation.objects.get().revoked_at, expired)

    def test_deleted_retained_group_rejects_new_bindings_but_preserves_existing_rights(self):
        active = self.change(activate_rule, self.save(self.basic))
        self.verify(("user", "00000001"))
        self.change(delete_rule, self.change(deactivate_rule, active))
        self.assert_groups(self.group.pk)
        group = f"{self.prefix}/groups/{self.group.pk}"
        csrf = self.browser.get("/api/csrf").json()["csrfToken"]
        features = self.browser.put(
            group + "/features", {"items": ["agent"], "revision": 0},
            content_type="application/json", HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(features.status_code, 400, features.content)
        self.assertEqual(features.json()["error"], "feature_policy_invalid")
        chat = self.browser.put(group + "/chat-policy", {
            "modelConfigRef": None, "sourceIds": [], "revision": 0, "priority": 1, "thinkingMode": None,
            "allowModelSwitch": True, "allowSourceSwitch": True,
        }, content_type="application/json", HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(chat.status_code, 409, chat.content)
        self.assertEqual(chat.json()["error"], "chat_policy_invalid")
        library = Source.objects.create(
            workspace=self.workspace, name="Library", sourceType="fileTree", createdBy=self.user, status="ready",
        )
        result = self.post(f"{self.prefix}/sources/{library.pk}/grants", {
            "workspaceGroupId": self.group.pk, "accessLevel": "read",
        })
        self.assertEqual(result.status_code, 400, result.content)
        self.assertFalse(SourceGrant.objects.filter(source=library).exists())
        audience = Audience.model_validate({"allMembers": False, "groupIds": [self.group.pk]})
        with self.assertRaises(AccessError):
            validate_audience(self.workspace.pk, audience, WorkspaceGroup.objects.none())
        validate_audience(self.workspace.pk, audience, WorkspaceGroup.objects.filter(pk=self.group.pk))
        self.assert_groups(self.group.pk)
