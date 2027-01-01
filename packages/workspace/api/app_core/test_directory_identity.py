"""Use signed callbacks and real admission records at the directory trust boundary."""
from urllib.parse import parse_qsl, urlsplit
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from onelogin.saml2.utils import OneLogin_Saml2_Utils as Utils
from onelogin.saml2.xml_utils import OneLogin_Saml2_XML as XML

from .directory_identity import apply_directory_status
from .identity import register_provider
from .identity_contract import SsoRejected
from .identity_groups import active_group_matches
from .identity_sync import PersonnelBatch, reconcile_people
from .identity_group_fixtures import create_group_rule
from .models import (
    DirectoryConnection, DirectoryGroup, DirectoryUser, ExternalIdentity, IdentityApplication, IdentityAuditEvent,
    IdentityGroup, IdentityProviderRegistration, IdentitySubjectState, IdentitySyncReceipt,
    Workspace, WorkspaceGroup, WorkspaceMembership,
)
from .sso_config import provider_for
from .test_federated_flows import CALLBACK, PATH, form, json_endpoints
from .test_managed_identity_providers import LINK, MANAGE
from .test_oidc_adapter import OidcIssuer
from .test_saml_adapter import NS, ORIGIN, signed_response, signing_pair
from .test_sso import BrowserFlow


TENANT = "aaaaaaaa-0000-bbbb-1111-222222222222"
OBJECT = "bbbbbbbb-0000-aaaa-1111-333333333333"
EXTERNAL = "directory-person-1"
PENDING = "/login?ssoError=sso_approval_pending"
DISABLED = "/login?ssoError=sso_account_unavailable"
CONFLICT = "/login?ssoError=sso_identity_conflict"


@override_settings(WEB_ORIGIN=ORIGIN)
class DirectorySignInTests(BrowserFlow, TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.okta = OidcIssuer("https://org.okta.test")
        cls.entra = OidcIssuer(f"https://login.microsoftonline.com/{TENANT}/v2.0")

    def configure(self, *, mode="automatic", managed=True, external_id=EXTERNAL, **protocol):
        policy = {"workspaceIds": [self.workspace.pk], "provisioningMode": mode}
        if mode != "linkOnly":
            policy["targetWorkspaceId"] = self.workspace.pk
        self.enterContext(self.settings(SSO_PROVIDERS=[{
            "providerId": "campus", "displayName": "Campus", **policy, **protocol,
        }]))
        register_provider(provider_for("campus").source)
        self.directory = DirectoryConnection.objects.create(provider_id="campus", managed=managed)
        self.person = DirectoryUser.objects.create(
            connection=self.directory, user_name="employee", external_id=external_id,
        )

    def oidc(self, op=None, **policy):
        self.op = op or self.okta
        self.configure(protocol="oidc", issuer=self.op.issuer, clientId=self.op.client_id,
                       clientSecret="test-only", **policy)
        self.documents = {
            self.op.issuer + "/.well-known/openid-configuration": self.op.metadata,
            self.op.metadata["jwks_uri"]: self.op.jwks,
        }
        json_endpoints(self, self.documents)

    def start(self, *, link=None):
        guest = link or Client(enforce_csrf_checks=True)
        if link:
            result = self.post(LINK, {"currentPassword": self.password, "returnTo": "/settings/security"}, guest)
        else:
            result = self.post(PATH + "/login", {"returnTo": "/workspaces"}, guest)
        self.assertEqual(result.status_code, 200, result.content)
        return guest, dict(parse_qsl(urlsplit(result.json()["authorizationUrl"]).query))

    def sign_in(self, expected="/workspaces", *, claims=None, profile=None, link=None, attempt=None):
        guest, query = attempt or self.start(link=link)
        signed = self.op.id_claims(query["nonce"]) | (claims if claims is not None else {"scimId": EXTERNAL})
        self.documents[self.op.metadata["token_endpoint"]] = {
            "token_type": "Bearer", "access_token": "test-only", "id_token": self.op.sign(signed),
        }
        self.documents[self.op.metadata["userinfo_endpoint"]] = {
            "sub": signed["sub"], "name": "Employee", **(profile or {}),
        }
        result = guest.get(CALLBACK, {"state": query["state"], "code": "ok"})
        self.assertEqual(result["Location"], ORIGIN + expected)
        if expected.startswith("/login"):
            self.assertEqual(guest.get("/api/me").status_code, 401)
        return guest

    def change(self, active, *, deleted=False):
        with transaction.atomic():
            IdentityProviderRegistration.objects.select_for_update().get(pk="campus")
            connection = DirectoryConnection.objects.select_for_update().get(pk="campus")
            user = DirectoryUser.objects.select_for_update().get(pk=self.person.pk)
            user.status_changed_at = timezone.now()
            user.active = active
            if deleted:
                user.deleted_at = user.status_changed_at
            user.save()
            apply_directory_status(connection, user)

    def test_oidc_tenant_and_object_are_signed_and_independent_of_sub(self):
        self.oidc(self.entra, external_id=OBJECT)
        correct = {"tid": TENANT, "oid": OBJECT}
        for claims in ({}, {"tid": TENANT}, {"tid": OBJECT, "oid": OBJECT},
                       {"tid": TENANT, "oid": "not-a-guid"}, {"scimId": OBJECT}):
            self.sign_in(DISABLED, claims=claims, profile=correct)
        self.assertFalse(ExternalIdentity.objects.exists())
        self.sign_in(claims={"tid": TENANT.upper(), "oid": OBJECT.upper()})
        self.person.refresh_from_db()
        identity = self.person.identity
        self.assertEqual((identity.subject, identity.user_id), ("subject", self.person.linked_user_id))
        self.sign_in(CONFLICT, claims={**correct, "sub": "unrelated"})
        self.sign_in(CONFLICT, claims={**correct, "oid": TENANT})
        self.assertEqual(ExternalIdentity.objects.count(), 1)
        self.assertNotIn(OBJECT, str(list(IdentityAuditEvent.objects.values())))

    def test_shared_authority_cannot_substitute_a_custom_key_for_a_tenant(self):
        self.oidc(OidcIssuer("https://login.microsoftonline.com/common/v2.0"))
        self.sign_in(DISABLED)
        self.assertFalse(ExternalIdentity.objects.exists())

    def test_okta_explicit_claim_and_managed_link_only(self):
        self.oidc(mode="linkOnly")
        self.sign_in(DISABLED, claims={"sub": EXTERNAL}, profile={"scimId": EXTERNAL})
        self.sign_in(DISABLED, claims={"scimId": [EXTERNAL]})
        self.sign_in(DISABLED, claims={"scimId": "employee"})
        self.sign_in("/login?ssoError=sso_identity_unlinked")
        self.change(False)
        self.sign_in("/settings/security?ssoError=sso_account_unavailable", link=self.browser)
        self.assertFalse(ExternalIdentity.objects.exists())
        self.change(True)
        self.sign_in("/settings/security?ssoNotice=linked", link=self.browser)
        guest = self.sign_in()
        self.assertEqual(guest.get("/api/me").json()["user"]["id"], str(self.user.pk))
        self.change(False, deleted=True)
        self.assertEqual(guest.get("/api/me").status_code, 401)
        self.assertEqual(self.browser.get("/api/me").status_code, 200)
        self.assertTrue(WorkspaceMembership.objects.filter(pk=self.membership.pk).exists())

    def test_setup_has_no_authority_and_cannot_hide_a_changed_identifier(self):
        self.oidc(managed=False)
        self.sign_in(claims={})
        self.sign_in()
        self.person.refresh_from_db()
        identity = self.person.identity
        self.assertIsNotNone(identity)
        other = DirectoryUser.objects.create(connection=self.directory, external_id="other", user_name="second")
        self.sign_in(claims={"scimId": other.external_id})
        self.assertFalse(DirectoryUser.objects.filter(identity=identity).exists())
        guest = self.sign_in()
        self.assertEqual(DirectoryUser.objects.get(identity=identity), self.person)
        self.change(False)
        self.assertEqual(guest.get("/api/me").status_code, 200)
        self.sign_in()
        self.assertFalse(IdentitySubjectState.objects.exists())

    def test_activation_rejects_a_callback_started_in_setup(self):
        self.oidc(managed=False)
        attempt = self.start()
        self.directory.managed = True
        self.directory.managed_at = timezone.now()
        self.directory.save()
        self.sign_in("/login?ssoError=sso_state_invalid", attempt=attempt)
        self.assertFalse(ExternalIdentity.objects.exists())
        self.sign_in()

    def test_reactivation_requires_a_new_callback_and_never_recreates_a_removed_membership(self):
        self.oidc()
        team = DirectoryGroup.objects.create(connection=self.directory, display_name="Directory team")
        team.members.add(self.person)
        group = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name="Readers")
        create_group_rule(target=IdentityGroup.objects.create(group=group), provider_id="campus",
                                         directory_group=team, conditions={})
        guest = self.sign_in()
        self.assertEqual(active_group_matches(self.workspace.pk).get().rule.target_id, group.pk)
        person = ExternalIdentity.objects.get()
        original = WorkspaceMembership.objects.get(user=person.user)
        other = Workspace.objects.create(name="Manual", createdBy=self.user)
        manual = WorkspaceMembership.objects.create(workspace=other, user=person.user)
        attempt = self.start()
        self.change(False)
        self.assertEqual(guest.get("/api/me").status_code, 401)
        self.assertFalse(WorkspaceMembership.objects.filter(pk=original.pk).exists())
        self.assertTrue(WorkspaceMembership.objects.filter(pk=manual.pk).exists())
        self.sign_in(DISABLED)
        self.change(True)
        self.sign_in("/login?ssoError=sso_state_invalid", attempt=attempt)
        self.assertEqual(guest.get("/api/me").status_code, 401)
        self.assertFalse(active_group_matches(self.workspace.pk).exists())
        self.sign_in()
        self.assertEqual(active_group_matches(self.workspace.pk).get().rule.target_id, group.pk)
        original.refresh_from_db()
        self.assertIsNotNone(original.revoked_at)
        self.assertIsNone(original.suspended_at)
        original.delete()
        self.change(False)
        self.change(True)
        self.sign_in("/login?ssoError=sso_workspace_not_allowed")
        self.assertEqual(WorkspaceMembership.all_objects.filter(user=person.user).get(), manual)

    def test_stop_before_and_after_approval_requires_a_fresh_application(self):
        self.oidc(mode="approval")
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        decisions = MANAGE + "/applications/{}/decision"
        self.sign_in(PENDING)
        pending = IdentityApplication.objects.get()
        self.change(False)
        self.assertEqual(self.post(decisions.format(pending.pk), {"decision": "approve"}).status_code, 404)
        self.change(True)
        self.sign_in(PENDING)
        new = IdentityApplication.objects.get()
        self.assertNotEqual(new.pk, pending.pk)
        self.assertEqual(self.post(decisions.format(new.pk), {"decision": "approve"}).status_code, 200)
        self.change(False)
        self.change(True)
        self.sign_in(PENDING)
        self.assertFalse(ExternalIdentity.objects.exists())
        self.assertEqual(self.post(decisions.format(IdentityApplication.objects.get().pk),
                                   {"decision": "approve"}).status_code, 200)
        self.sign_in()
        self.assertEqual(ExternalIdentity.objects.count(), 1)

    directory_path = "/api/admin/identity-providers/campus/directory"

    def directory_state(self):
        result = self.browser.get(self.directory_path)
        self.assertEqual(result.status_code, 200)
        return result.json()

    def manage(self, action, *, revision=None, status=200):
        if revision is None:
            revision = self.directory_state()["activationRevision" if action == "enable" else "revision"]
        response = self.post(self.directory_path, {"action": action, "revision": revision})
        self.assertEqual(response.status_code, status)
        return response.json()

    def unlink_owner(self, identity):
        if not identity.user.has_usable_password():
            identity.user.set_password(self.password)
            identity.user.save(update_fields=["password"])
        local = Client(enforce_csrf_checks=True)
        local.force_login(identity.user)
        path = f"/api/account/external-identities/{identity.pk}/unlink"
        self.assertEqual(self.post(path, {"currentPassword": self.password}, local).status_code, 200)
        return local

    def rebind_in_setup(self, *, managed_at_unlink, other_account=False):
        self.oidc()
        self.sign_in()
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        identity = ExternalIdentity.objects.get()
        member = WorkspaceMembership.objects.get(user=identity.user)
        if not managed_at_unlink:
            self.manage("disable")
        local = self.unlink_owner(identity)
        if managed_at_unlink:
            self.manage("disable")
        self.sign_in("/settings/security?ssoNotice=linked", link=self.browser if other_account else local)
        member.refresh_from_db()
        self.assertEqual(member.provisioned_by, identity.pk)
        self.assertEqual(member.suspended_at is not None, managed_at_unlink)
        self.manage("rotate")
        return member

    def test_managed_unlink_then_setup_relink_restores_only_on_activation(self):
        member = self.rebind_in_setup(managed_at_unlink=True)
        cutoff = member.revoked_at
        self.assertIsNotNone(cutoff)
        self.manage("enable")
        member.refresh_from_db()
        self.assertEqual(member.provisioned_by, ExternalIdentity.objects.get().pk)
        self.assertIsNone(member.suspended_at)
        self.assertEqual(member.revoked_at, cutoff)
        self.sign_in()
        self.change(False)
        self.assertFalse(WorkspaceMembership.objects.filter(pk=member.pk).exists())

    def test_unlink_and_relink_outside_management_retargets_the_next_stop(self):
        member = self.rebind_in_setup(managed_at_unlink=False)
        self.manage("enable")
        self.change(False)
        self.assertFalse(WorkspaceMembership.objects.filter(pk=member.pk).exists())

    def test_activation_cannot_transfer_an_admission_to_a_different_local_account(self):
        member = self.rebind_in_setup(managed_at_unlink=True, other_account=True)
        self.assertEqual(self.directory_state()["unmatchedCount"], 1)
        self.assertEqual(self.manage("enable", status=409)["error"], "directory_not_ready")
        member.refresh_from_db()
        self.assertIsNotNone(member.suspended_at)
        self.assertNotEqual(member.user_id, ExternalIdentity.objects.get().user_id)

    def test_activation_does_not_recreate_a_deleted_membership(self):
        member = self.rebind_in_setup(managed_at_unlink=True)
        member.delete()
        self.manage("enable")
        self.assertFalse(WorkspaceMembership.all_objects.filter(user=member.user).exists())

    def test_activation_of_a_relink_does_not_take_over_a_new_invitation(self):
        member = self.rebind_in_setup(managed_at_unlink=True)
        member.delete()
        invited = WorkspaceMembership.objects.create(user=member.user, workspace=self.workspace, invited_by=self.user)
        self.manage("enable")
        self.change(False)
        self.assertEqual(WorkspaceMembership.all_objects.filter(user=member.user).get(), invited)
        invited.refresh_from_db()
        self.assertEqual(invited.provisioned_by, "")
        self.assertIsNone(invited.suspended_at)

    def test_disabled_owner_aborts_activation_without_transferring_the_admission(self):
        member = self.rebind_in_setup(managed_at_unlink=True)
        previous = member.provisioned_by
        member.user.is_active = False
        member.user.save(update_fields=["is_active"])
        before = self.directory_state()
        self.assertEqual((before["linkedCount"], before["unmatchedCount"], before["conflictCount"]), (1, 0, 1))
        self.assertEqual(self.manage("enable", status=409)["error"], "directory_not_ready")
        self.assertEqual(self.directory_state(), before)
        self.assertFalse(IdentityAuditEvent.objects.filter(action="directory_enable").exists())
        member.refresh_from_db()
        self.assertEqual(member.provisioned_by, previous)
        self.assertIsNotNone(member.suspended_at)

    def test_same_counts_but_a_new_link_requires_a_fresh_activation_review(self):
        member = self.rebind_in_setup(managed_at_unlink=True)
        before = self.directory_state()
        local = self.unlink_owner(ExternalIdentity.objects.get())
        self.sign_in("/settings/security?ssoNotice=linked", link=local)
        after = self.directory_state()
        self.assertEqual(before["linkedCount"], after["linkedCount"])
        self.assertEqual(before["revision"], after["revision"])
        result = self.manage("enable", status=409, revision=before["activationRevision"])
        self.assertEqual(result["error"], "directory_changed")
        self.sign_in("/settings/security?ssoNotice=linked", link=local)
        self.assertEqual(self.directory_state(), after)
        self.manage("enable")
        member.refresh_from_db()
        self.assertIsNone(member.suspended_at)
        self.assertEqual(member.provisioned_by, ExternalIdentity.objects.get().pk)

    def test_unlink_in_setup_keeps_the_group_cutoff_after_a_new_login(self):
        self.oidc(managed=False, allowedAttributes=["groups"])
        group = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name="Readers")
        create_group_rule(
            target=IdentityGroup.objects.create(group=group), provider_id="campus",
            conditions={"match": "all", "conditions": [
                {"attribute": "groups", "operator": "contains", "values": ["readers"]},
            ]},
        )
        claims = {"scimId": EXTERNAL, "groups": ["readers"]}
        self.sign_in(claims=claims)
        issued = timezone.now()
        self.assertTrue(active_group_matches(self.workspace.pk, issued_at=issued).exists())
        identity = ExternalIdentity.objects.get()
        local = self.unlink_owner(identity)
        self.sign_in("/settings/security?ssoNotice=linked", link=local)
        self.sign_in(claims=claims)
        self.assertTrue(active_group_matches(self.workspace.pk).exists())
        self.assertFalse(active_group_matches(self.workspace.pk, issued_at=issued).exists())

    def test_explicit_relink_keeps_the_local_owner_and_revocation_cutoff(self):
        self.oidc()
        guest = self.sign_in()
        identity = ExternalIdentity.objects.get()
        member = WorkspaceMembership.objects.get(user=identity.user)
        local = self.unlink_owner(identity)
        self.assertFalse(WorkspaceMembership.objects.filter(pk=member.pk).exists())
        self.assertEqual(guest.get("/api/me").status_code, 401)
        self.sign_in(CONFLICT)
        self.sign_in("/settings/security?ssoError=sso_identity_conflict", link=self.browser)
        self.assertFalse(ExternalIdentity.objects.exists())
        self.assertEqual(get_user_model().objects.count(), 2)
        self.sign_in("/settings/security?ssoNotice=linked", link=local)
        replacement = ExternalIdentity.objects.get()
        self.assertEqual(replacement.user_id, identity.user_id)
        self.assertNotEqual(replacement.pk, identity.pk)
        member.refresh_from_db()
        self.assertEqual(member.provisioned_by, replacement.pk)
        self.assertIsNone(member.suspended_at)
        self.assertIsNotNone(member.revoked_at)
        self.change(False)
        self.assertFalse(WorkspaceMembership.objects.filter(pk=member.pk).exists())

    def test_managed_directory_reserves_writes_but_keeps_the_command_preview(self):
        self.oidc()
        self.sign_in()
        batch = PersonnelBatch.model_validate({
            "requestId": uuid4(), "providerId": "campus", "observedAt": timezone.now(),
            "kind": "delta", "people": [{"subject": "subject", "enabled": False}],
        })
        self.assertEqual(reconcile_people(batch)["counts"]["suspend"], 1)
        with self.assertRaisesRegex(SsoRejected, "identity_sync_directory_managed"):
            reconcile_people(batch, apply=True)
        self.assertFalse(IdentitySyncReceipt.objects.exists())
        self.assertFalse(IdentitySubjectState.objects.exists())

    def test_only_completed_commands_can_replay_across_a_change_of_writer(self):
        self.oidc(managed=False)
        self.sign_in()
        original = PersonnelBatch.model_validate({
            "requestId": uuid4(), "providerId": "campus", "observedAt": timezone.now(),
            "kind": "delta", "people": [{"subject": "subject", "enabled": True}],
        })
        receipt = reconcile_people(original, apply=True)
        old = PersonnelBatch.model_validate({
            "requestId": uuid4(), "providerId": "campus", "observedAt": timezone.now(),
            "kind": "snapshot", "people": [],
        })
        confirmation = reconcile_people(old)["confirmation"]
        self.directory.managed = True
        self.directory.managed_at = timezone.now()
        self.directory.save()
        self.change(False)
        self.assertEqual(reconcile_people(original, apply=True), receipt)
        self.assertFalse(IdentitySubjectState.objects.get().enabled)
        self.change(True)
        self.directory.managed = False
        self.directory.managed_at = timezone.now()
        self.directory.save()
        with self.assertRaisesRegex(SsoRejected, "identity_sync_expired"):
            reconcile_people(old, apply=True, confirmation=confirmation)
        self.assertTrue(IdentitySubjectState.objects.get().enabled)
        self.assertEqual(IdentitySyncReceipt.objects.count(), 1)

    def saml_sign_in(self, issuer, external_id, signed):
        keypair = signing_pair()
        self.configure(protocol="saml", idpEntityId=issuer, ssoUrl="https://login.example.test/sso",
                       idpCertificates=[keypair[0]], external_id=external_id)

        def attributes(assertion):
            statement = assertion.find("saml:AttributeStatement", NS)
            for name, value in signed.items():
                field = statement.makeelement(f"{{{NS['saml']}}}Attribute", Name=name)
                field.append(statement.makeelement(f"{{{NS['saml']}}}AttributeValue"))
                field[0].text = value
                statement.append(field)

        guest, request = self.start()
        xml = XML.to_etree(Utils.decode_base64_and_inflate(request["SAMLRequest"]))
        fields = {"RelayState": request["RelayState"], "SAMLResponse": signed_response(
            keypair, xml.get("ID"), issuer=issuer, change=attributes)}
        handoff = form(CALLBACK, fields)
        self.assertEqual(handoff.status_code, 303)
        self.assertEqual(guest.get(handoff["Location"])["Location"], ORIGIN + "/workspaces")
        self.person.refresh_from_db()
        self.assertEqual(self.person.identity.subject, "campus-42")

    def test_saml_directory_id_survives_the_verified_browser_handoff(self):
        self.saml_sign_in(f"https://sts.windows.net/{TENANT}/", OBJECT, {
            "http://schemas.microsoft.com/identity/claims/tenantid": TENANT,
            "http://schemas.microsoft.com/identity/claims/objectidentifier": OBJECT,
        })

    def test_saml_explicit_scim_id_remains_separate_from_name_id(self):
        self.saml_sign_in("https://org.okta.test", EXTERNAL, {"scimId": EXTERNAL})
