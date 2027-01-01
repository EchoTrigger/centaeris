from datetime import timedelta
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from .assets import store_bytes
from .identity import register_provider
from .identity_group_fixtures import create_group_rule
from .models import (
    ExternalIdentity, IdentityAuditEvent, IdentityGroup, IdentityGroupMatch, IdentityGroupPause,
    IdentityGroupRule, IdentityGroupVerification, Source, SourceAudience, SourceGrant, SourceObject,
    Workspace, WorkspaceFeaturePolicy, WorkspaceGroup, WorkspaceMembership,
)
from .shared_source_scope import can_select_shared_sources
from .sso_config import provider_for
from .test_identity_provisioning import PENDING, ProvisioningFlow
from .test_managed_identity_providers import LINK, ORIGIN
from .workspace_access import readable_sources_for_memberships, source_access_level_for_membership


@override_settings(WEB_ORIGIN=ORIGIN)
class IdentityGroupLoginTests(ProvisioningFlow, TestCase):
    def setUp(self):
        super().setUp()
        self.version = self.enable(allowedAttributes=["org.types"])
        self.prefix = f"/api/workspaces/{self.workspace.pk}"
        self.student, self.student_source = self.restricted("student")
        self.staff, self.staff_source = self.restricted("staff")
        self.server.claims = {"org": {"types": ["student"]}}

    def group(self, name, kind="custom"):
        return WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name=name, kind=kind)

    def source(self, name, group, access="read"):
        source = Source.objects.create(
            workspace=self.workspace, sourceType="fileTree", createdBy=self.user, name=name, status="ready",
        )
        SourceGrant.objects.create(
            workspace=self.workspace, source=source, workspaceGroup=group, accessLevel=access, createdBy=self.user,
        )
        return source

    def restricted(self, category):
        group = self.group(category)
        target = IdentityGroup.objects.create(group=group, exclusive_set="category")
        create_group_rule(
            target=target, provider_id="campus",
            conditions={"match": "all", "conditions": [
                {"attribute": "org.types", "operator": "contains", "values": [category]},
            ]},
        )
        source = self.source(category, group, "control")
        SourceAudience.objects.create(group=target, source=source)
        return group, source

    def member(self):
        return WorkspaceMembership.objects.get(workspace=self.workspace, role="member")

    def visible(self, browser):
        response = browser.get(self.prefix + "/sources")
        self.assertEqual(response.status_code, 200, response.content)
        return {source["name"] for source in response.json()["sources"]}

    def test_rule_matches_do_not_report_grants_when_two_categories_conflict(self):
        browser = self.sign_in()
        self.server.claims = {"org": {"types": ["student", "staff"]}}
        self.sign_in()
        self.assertEqual(self.visible(browser), set())
        events = IdentityAuditEvent.objects.filter(resource_type="identity_group_rule")
        self.assertCountEqual(events.values_list("action", flat=True), ["identity_group_matched"] * 2)
        self.server.claims = {"org": {"types": ["staff"]}}
        self.sign_in()
        self.assertEqual(self.visible(browser), {"staff"})
        self.assertEqual(events.filter(action="identity_group_unmatched").count(), 1)

    def test_live_automatic_group_assignment_changes_the_existing_browsers_features(self):
        WorkspaceFeaturePolicy.objects.create(group=self.student, items=["agent"])
        WorkspaceFeaturePolicy.objects.create(group=self.staff, items=["agent", "library"])
        browser = self.sign_in()

        def features():
            data = browser.get("/api/workspaces").json()["workspaces"]
            return next(row["featureItems"] for row in data if row["id"] == self.workspace.pk)

        self.assertEqual(features(), ["agent"])
        self.assertTrue(can_select_shared_sources(self.member(), (self.student_source.pk,)))
        self.server.claims = {"org": {"types": ["staff"]}}
        self.sign_in()
        self.assertEqual(features(), ["agent", "library"])
        self.assertFalse(can_select_shared_sources(self.member(), (self.student_source.pk,)))

    def test_first_login_and_role_change_recheck_an_open_session_and_its_selection(self):
        browser = self.sign_in()
        member = self.member()
        self.assertEqual(self.visible(browser), {"student"})
        self.assertTrue(can_select_shared_sources(member, (self.student_source.pk,)))
        self.assertFalse(can_select_shared_sources(member, (self.staff_source.pk,)))
        self.assertIsNone(source_access_level_for_membership(member, self.staff_source))
        self.assertFalse(self.student.members.exists())
        manual = self.group("project")
        manual.members.add(member)
        self.source("project", manual)
        self.server.claims = {"org": {"types": ["staff"]}}
        self.sign_in()
        self.assertEqual(self.visible(browser), {"staff", "project"})
        self.assertFalse(can_select_shared_sources(member, (self.student_source.pk,)))
        self.assertTrue(can_select_shared_sources(member, (self.staff_source.pk,)))
        self.assertEqual(IdentityGroupVerification.objects.count(), 1)
        self.assertEqual(IdentityGroupMatch.objects.count(), 1)
        self.assertEqual(IdentityAuditEvent.objects.filter(action="identity_group_unmatched").count(), 1)
        self.assertIn("student", self.visible(self.browser))

    def test_relinking_a_local_account_preserves_manual_grants_but_requires_fresh_profile_authority(self):
        user = get_user_model().objects.create_user(username="local@example.test", password=self.password)
        member = WorkspaceMembership.objects.create(workspace=self.workspace, user=user)
        members = WorkspaceMembership.objects.filter(pk=member.pk)
        project = self.group("project")
        project.members.add(member)
        self.source("project", project)
        local = Client(enforce_csrf_checks=True)
        local.force_login(user)
        proof = {"currentPassword": self.password}

        def link_and_sign_in():
            callback = self.approve(self.post(LINK, proof, local))
            self.assertIn("ssoNotice=linked", local.get(callback)["Location"])
            self.sign_in()

        def libraries(issued):
            sources = readable_sources_for_memberships(self.workspace.pk, members, issued_at=issued)
            return set(sources.values_list("name", flat=True))

        link_and_sign_in()
        issued = timezone.now()
        self.assertEqual(libraries(issued), {"student", "project"})
        identity = ExternalIdentity.objects.get(user=user)
        unlink = f"/api/account/external-identities/{identity.pk}/unlink"
        self.assertEqual(self.post(unlink, proof, local).status_code, 200)
        self.assertEqual(libraries(issued), {"project"})
        link_and_sign_in()
        self.assertEqual(libraries(issued), {"project"})
        self.assertEqual(libraries(timezone.now()), {"student", "project"})

    def test_old_browser_loses_file_listing_and_download_when_the_user_changes_groups(self):
        from .tests import streaming_response_bytes

        browser = self.sign_in()
        metadata = store_bytes(b"notice", "sources", "Notice.txt", "text/plain")
        metadata.pop("safeFilename")
        item = SourceObject.objects.create(
            workspace=self.workspace, source=self.student_source, objectType="file", displayPath="Notice.txt",
            status="ready", sourceVersion=metadata["sha256"], **metadata,
        )
        listing = f"{self.prefix}/sources/{self.student_source.pk}/objects"
        download = f"/api/source-objects/{item.pk}/download"
        self.assertEqual(browser.get(listing).status_code, 200)
        response = browser.get(download)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(streaming_response_bytes(response), b"notice")
        self.server.claims = {"org": {"types": ["staff"]}}
        self.sign_in()
        self.assertEqual(browser.get(listing).status_code, 404)
        self.assertEqual(browser.get(download).status_code, 404)

    def test_unknown_missing_malformed_and_conflicting_identities_cannot_use_either_library(self):
        browser = self.sign_in()
        for claims in ({}, {"org": {"types": ["other"]}}, {"org": {"types": ["student", False]}},
                       {"org": {"types": ["staff", "student"]}}):
            with self.subTest(claims=claims):
                self.server.claims = claims
                self.sign_in()
                self.assertEqual(self.visible(browser), set())
                self.server.claims = {"org": {"types": ["student"]}}
                self.sign_in()
                self.assertEqual(self.visible(browser), {"student"})

    def test_a_member_with_control_cannot_broaden_audience_or_edit_an_automatic_group(self):
        guest = self.sign_in()
        member = self.member()
        everyone = self.group("Everyone", "all_members")
        path = f"{self.prefix}/sources/{self.student_source.pk}/grants"
        body = {"workspaceGroupId": everyone.pk, "accessLevel": "read"}
        self.assertEqual(guest.get(path).status_code, 200)
        self.assertEqual(self.post(path, body, guest).status_code, 400)
        # Even inconsistent data cannot turn a general grant into identity evidence.
        SourceGrant.objects.create(
            workspace=self.workspace, source=self.staff_source, workspaceGroup=everyone, createdBy=self.user,
        )
        self.staff.members.add(member)
        self.assertEqual(self.visible(guest), {"student"})
        self.assertFalse(can_select_shared_sources(member, (self.staff_source.pk,)))
        path = f"{self.prefix}/groups/{self.staff.pk}/members"
        self.assertEqual(self.browser.get(path).json()["members"], [])
        csrf = self.browser.get("/api/csrf").json()["csrfToken"]
        response = self.browser.put(f"{path}/{member.pk}", json.dumps({}), content_type="application/json",
                                    HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(response.status_code, 409, response.content)

    def test_two_sources_cannot_grant_conflicting_groups_and_only_lose_their_own_matches(self):
        browser = self.sign_in()
        member = self.member()
        self.enterContext(self.settings(SSO_PROVIDERS=[{
            **self.reference, "providerId": "partner", "displayName": "Partner", "subjectField": "sub",
            "allowedAttributes": ["org.types"],
        }]))
        partner = provider_for("partner").source
        register_provider(partner)
        ExternalIdentity.objects.create(
            user=member.user, provider_id=partner.provider_id, provider_name=partner.display_name,
            provider_fingerprint=partner.fingerprint, subject=ExternalIdentity.objects.get().subject,
        )
        staff_rule = IdentityGroupRule.objects.get(target_id=self.staff.pk)
        create_group_rule(target=staff_rule.target, provider_id="partner", conditions=staff_rule.policy.conditions)
        self.server.claims = {"org": {"types": ["staff"]}}
        guest = Client(enforce_csrf_checks=True)
        with patch.object(self.server, "redirect_uri", ORIGIN + "/api/sso/partner/callback"):
            callback = self.approve(self.post("/api/sso/partner/login", {"returnTo": "/workspaces"}, guest))
            self.assertEqual(guest.get(callback)["Location"], ORIGIN + "/workspaces")
        self.assertEqual(IdentityGroupMatch.objects.count(), 2)
        self.assertEqual(self.visible(browser), set())
        self.assertEqual(self.visible(guest), set())
        self.server.claims = {}
        self.sign_in()
        self.assertEqual(self.visible(browser), {"staff"})
        self.assertEqual(IdentityGroupMatch.objects.get().rule.provider_id, "partner")
        with self.settings(SSO_PROVIDERS=[]):
            self.assertEqual(self.visible(browser), set())

    def test_workspace_outside_provider_scope_cannot_receive_a_match(self):
        self.sign_in()
        other = Workspace.objects.create(name="Other", createdBy=self.user)
        member = WorkspaceMembership.objects.create(workspace=other, user=self.member().user, role="member")
        group = WorkspaceGroup.objects.create(workspace=other, createdBy=self.user, name="Other students", kind="custom")
        create_group_rule(
            target=IdentityGroup.objects.create(group=group), provider_id="campus",
            conditions=IdentityGroupRule.objects.get(target_id=self.student.pk).policy.conditions,
        )
        self.assertEqual(self.visible(self.sign_in()), {"student"})
        self.assertFalse(IdentityGroupVerification.objects.filter(membership=member).exists())

    def test_approval_does_not_reuse_attributes_from_application(self):
        self.edit(version=self.version, provisioningMode="approval", targetWorkspaceId=self.workspace.pk,
                  allowedAttributes=["org.types"])
        self.server.claims["preferred_username"] = "Applicant"
        self.sign_in(PENDING)
        self.decide(self.pending()[0]["id"])
        self.assertFalse(IdentityGroupVerification.objects.exists())
        self.server.claims = {"org": {"types": ["staff"]}}
        self.assertEqual(self.visible(self.sign_in()), {"staff"})

    def test_rule_changes_require_replacement_and_invalidate_previous_matches(self):
        browser = self.sign_in()
        rule = IdentityGroupRule.objects.get(target_id=self.student.pk)
        original = rule.policy.conditions
        rule.policy = IdentityGroupRule.objects.get(target_id=self.staff.pk).policy
        with self.assertRaisesMessage(ValueError, "identity_group_rule_immutable"):
            rule.save()
        with self.assertRaisesMessage(ValueError, "identity_group_rule_immutable"):
            IdentityGroupRule.objects.filter(pk=rule.pk).update(policy=rule.policy)
        with self.assertRaisesMessage(ValueError, "identity_group_rule_immutable"):
            IdentityGroupRule.objects.bulk_create(
                [rule], update_conflicts=True, unique_fields=["id"], update_fields=["policy"],
            )
        other = IdentityGroup.objects.create(group=self.group("project"))
        with self.assertRaisesMessage(ValueError, "identity_group_rule_immutable"):
            other.rules.add(rule)
        rule.refresh_from_db()
        self.assertEqual(rule.target_id, self.student.pk)
        self.assertEqual(self.visible(browser), {"student"})
        rule.delete()
        create_group_rule(target=self.student.identity_group, provider_id="campus", conditions=original)
        self.assertEqual(self.visible(browser), set())
        self.sign_in()
        self.assertEqual(self.visible(browser), {"student"})

    def test_earlier_callback_cannot_restore_a_lost_qualification(self):
        browser = self.sign_in()
        late, callback = self.begin()
        self.server.claims = {}
        self.sign_in()
        self.assertEqual(self.visible(browser), set())
        self.server.claims = {"org": {"types": ["student"]}}
        self.assertEqual(late.get(callback)["Location"], ORIGIN + "/workspaces")
        self.assertEqual(self.visible(browser), set())

    def test_pause_expiry_and_provider_disable_apply_outside_the_login_session(self):
        self.sign_in()
        member = self.member()
        pause = IdentityGroupPause.objects.create(workspace=self.workspace, user=member.user)
        self.sign_in()
        self.assertFalse(can_select_shared_sources(member, (self.student_source.pk,)))
        pause.delete()
        IdentityGroupVerification.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertFalse(can_select_shared_sources(member, (self.student_source.pk,)))
        self.sign_in()
        self.assertTrue(can_select_shared_sources(member, (self.student_source.pk,)))
        disabled = self.toggle(self.version, False)
        self.assertFalse(can_select_shared_sources(member, (self.student_source.pk,)))
        self.toggle(disabled, True)
        self.assertFalse(can_select_shared_sources(member, (self.student_source.pk,)))
        self.sign_in()
        self.assertTrue(can_select_shared_sources(member, (self.student_source.pk,)))
        ExternalIdentity.objects.get(user=member.user).delete()
        self.assertFalse(can_select_shared_sources(member, (self.student_source.pk,)))
