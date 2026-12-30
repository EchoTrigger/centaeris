"""OAuth sign-in, administrator review and account isolation against PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
import hashlib
import json
from threading import Barrier
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.tokens import default_token_generator
from django.db import connections
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from django.utils.http import urlsafe_base64_encode
from jsonschema import Draft202012Validator

from .managed_oauth import saved_configurations
from .migration_testing import isolated_migration_database, migrate_current
from .models import (
    ExternalIdentity, IdentityApplication, IdentityAuditEvent, Installation, PasswordResetMail,
    Workspace, WorkspaceInvitation, WorkspaceMembership,
)
from .oauth_adapter import OAuthAdapter
from .provider_management import decide_application
from .test_managed_identity_providers import LINK, LOGIN, MANAGE, ORIGIN, ManagedProviderFlow


APPLICATIONS = MANAGE + "/applications"
DECISION = "applications/{applicationId}/decision"
PENDING = "/login?ssoError=sso_approval_pending"
CONFLICT = "/login?ssoError=sso_provisioning_conflict"


class ProvisioningFlow(ManagedProviderFlow):
    def enable(self, mode="automatic", *, target=None, **changes):
        body = self.edit(provisioningMode=mode, targetWorkspaceId=target or self.workspace.pk, **changes)
        return self.toggle(body["provider"]["revision"], True)

    def begin(self, account="alice"):
        guest = Client(enforce_csrf_checks=True)
        return guest, self.approve(self.post(LOGIN, {"returnTo": "/workspaces"}, guest), account=account)

    def sign_in(self, expected="/workspaces", *, account="alice"):
        guest, callback = self.begin(account)
        self.assertEqual(guest.get(callback)["Location"], ORIGIN + expected)
        if expected.startswith("/login"):
            self.assertEqual(guest.get("/api/me").status_code, 401)
        return guest

    def pending(self):
        return self.contract(self.admin.get(APPLICATIONS), "applications")["applications"]

    def decide(self, key, decision="approve", status=200):
        response = self.post(f"{APPLICATIONS}/{key}/decision", {"decision": decision}, self.admin)
        return self.contract(response, DECISION, status)

    def no_account(self):
        self.assertEqual(get_user_model().objects.count(), 2)
        self.assertFalse(ExternalIdentity.objects.exists())
        self.assertEqual(WorkspaceMembership.objects.get().pk, self.membership.pk)


@override_settings(WEB_ORIGIN=ORIGIN)
class ProvisioningTests(ProvisioningFlow, TestCase):
    def assert_private_labels(self, guest):
        identity = ExternalIdentity.objects.select_related("user").get()
        user = identity.user
        me = guest.get("/api/me").json()["user"]
        members = self.browser.get(f"/api/workspaces/{self.workspace.pk}/members").json()["members"]
        member = next(row for row in members if row["userId"] == str(user.pk))
        account = guest.get("/api/account/external-identities").json()["providers"][0]["identity"]
        self.assertEqual((me["email"], member["email"], user.email), ("", "", ""))
        self.assertEqual((me["displayName"], member["displayName"], user.first_name), ("", "", ""))
        self.assertEqual((account["displayName"], identity.display_name), ("", ""))
        responses = str((me, member, account)).casefold()
        for private in (user.username, identity.subject, self.server.claims["email"].strip()):
            self.assertNotIn(private.casefold(), responses)

    def test_automatic_private_labels_never_become_contact_or_account_names(self):
        self.enable()
        self.server.claims = {"sub": "X9Z", "email": " Private@Example.test ", "name": "  PRIVATE@example.TEST "}
        self.assert_private_labels(self.sign_in())
        self.server.claims["name"] = "  x9z "
        self.assert_private_labels(self.sign_in())

    def test_approval_uses_only_non_private_labels_in_review_and_after_creation(self):
        self.enable("approval")
        self.server.claims = {"name": " TEST-ALICE ", "email": " Private@Example.test ",
                              "preferred_username": " private@EXAMPLE.test "}
        self.sign_in("/login?ssoError=sso_profile_invalid")
        self.assertEqual(self.pending(), [])
        self.server.claims["preferred_username"] = "  Applicant  "
        self.sign_in(PENDING)
        row, = self.pending()
        self.assertEqual((row["displayName"], row["loginName"]), ("", "Applicant"))
        self.decide(row["id"])
        self.server.claims["name"] = "private@example.test"
        self.assert_private_labels(self.sign_in())
        self.server.claims["name"] = "test-alice"
        self.assert_private_labels(self.sign_in())

    def test_existing_local_binding_preserves_local_labels_without_applying_new_account_requirements(self):
        self.enable("approval")
        self.user.first_name = "Local name"
        self.user.save(update_fields=["first_name"])
        self.server.claims = {"email": self.user.email, "name": self.user.email.upper()}
        guest, started_before_link = self.begin()
        callback = self.approve(self.post(LINK, {"currentPassword": self.password}))
        self.assertIn("ssoNotice=linked", self.browser.get(callback)["Location"])
        self.assertEqual(ExternalIdentity.objects.get().display_name, "")
        self.server.claims["name"] = " TEST-ALICE "
        self.assertEqual(guest.get(started_before_link)["Location"], ORIGIN + "/workspaces")
        me = guest.get("/api/me").json()["user"]
        self.assertEqual((me["id"], me["displayName"], me["email"]), (str(self.user.pk), "Local name", self.user.email))
        self.assertEqual(ExternalIdentity.objects.get().display_name, "")
        self.assertEqual(self.pending(), [])

    def test_preapproval_callback_cannot_use_a_binding_created_by_a_later_login(self):
        self.enable("approval")
        self.sign_in(PENDING)
        early, callback = self.begin()
        self.decide(self.pending()[0]["id"])
        current = self.sign_in()
        self.assertFalse(IdentityApplication.objects.exists())
        self.assertEqual(early.get(callback)["Location"], ORIGIN + "/login?ssoError=sso_state_invalid")
        self.assertEqual(early.get("/api/me").status_code, 401)
        self.assertEqual(current.get("/api/me").status_code, 200)
        self.assertEqual(self.sign_in().get("/api/me").json(), current.get("/api/me").json())

    def test_link_only_defaults_invalid_targets_and_mutable_subjects(self):
        for invalid in (
            {"provisioningMode": "automatic"}, {"provisioningMode": "approval", "targetWorkspaceId": "other"},
            {"targetWorkspaceId": self.workspace.pk}, {"provisioning_mode": "automatic"},
            {"provisioningMode": "open"}, {"role": "admin"}, {"target_workspace_id": self.workspace.pk},
            {"provisioningMode": "automatic", "targetWorkspaceId": self.workspace.pk, "subjectField": "user.email"},
            {"provisioningMode": "approval", "targetWorkspaceId": self.workspace.pk, "subjectField": "preferred_username"},
        ):
            with self.subTest(invalid=invalid):
                self.edit("validate", status=400, **invalid)
        version = self.toggle(self.edit()["provider"]["revision"], True)
        config = self.read()["providers"][0]["configuration"]
        self.assertEqual(config["provisioningMode"], "linkOnly")
        self.assertIsNone(config["targetWorkspaceId"])
        self.sign_in("/login?ssoError=sso_identity_unlinked")
        self.assertEqual(self.edit(version=version, **config)["provider"]["revision"], version)
        self.no_account()

    @override_settings(PASSWORD_RESET_ENABLED=True)
    def test_passwordless_account_has_one_ordinary_membership_and_no_recovery_by_username(self):
        other = Workspace.objects.create(name="Other", createdBy=self.actor)
        self.enable(workspaceIds=[self.workspace.pk, other.pk], target=other.pk)
        self.server.claims = {"role": "owner", "isStaff": True, "isSuperuser": True, "name": "New member"}
        guest = self.sign_in()
        identity = ExternalIdentity.objects.select_related("user").get()
        user = identity.user
        self.assertFalse(user.is_superuser or user.is_staff or user.has_usable_password() or user.email)
        self.assertNotIn(identity.subject, user.username)
        self.assertNotIn("@", user.username)
        membership = user.workspace_memberships.get()
        self.assertEqual((membership.workspace_id, membership.role), (other.pk, "member"))
        me = guest.get("/api/me").json()
        self.assertEqual(me, {"user": {
            "id": str(user.pk), "email": "", "displayName": "New member", "canVerifyPassword": False,
            "isExternalLogin": True, "isStaff": False, "isSuperuser": False,
        }})
        spec = self.schema["paths"]["/api/me"]["get"]["responses"]
        schema = next(v for k, v in spec.items() if str(k) == "200")["content"]["application/json"]["schema"]
        Draft202012Validator({**schema, "components": self.schema["components"]}).validate(me)
        base = f"/api/account/external-identities/{identity.pk}/unlink"
        self.assertEqual(self.post(base, {"currentPassword": self.password}, guest).status_code, 409)
        self.assertEqual(self.post(LINK, {"currentPassword": self.password}, guest).status_code, 403)
        self.assertEqual(self.post("/api/account/password-reset-requests", {"email": user.username}).status_code, 202)
        self.assertFalse(PasswordResetMail.objects.exists())
        reset = self.post("/api/account/password-resets", {
            "uid": urlsafe_base64_encode(str(user.pk).encode()), "token": default_token_generator.make_token(user),
            "newPassword": self.password,
        })
        self.assertEqual(reset.json(), {"error": "account_password_reset_invalid"})
        user.refresh_from_db()
        self.assertFalse(user.has_usable_password())
        self.assertEqual(self.post("/api/logout", {}, guest).status_code, 200)
        self.assertEqual(guest.get("/api/me").status_code, 401)
        self.assertEqual(self.sign_in().get("/api/me").json(), me)
        provisioned = IdentityAuditEvent.objects.get(action="account_provisioned")
        self.assertEqual((provisioned.identity_id, provisioned.workspace_id), (identity.pk, other.pk))

    def test_passwordless_member_cannot_become_owner_or_regain_removed_membership(self):
        self.enable()
        self.server.claims = {"name": "", "email": "contact@example.test", "email_verified": True}
        guest = self.sign_in()
        user = ExternalIdentity.objects.get().user
        membership = user.workspace_memberships.get()
        base = f"/api/workspaces/{self.workspace.pk}"
        members = self.browser.get(base + "/members").json()["members"]
        listed = next(row for row in members if row["userId"] == str(user.pk))
        self.assertEqual((listed["email"], listed["displayName"]), ("", ""))
        self.assertNotIn(user.username, str(members) + str(guest.get("/api/me").json()))
        result = self.post(base + "/owner-transfer", {
            "targetMembershipId": membership.pk, "currentPassword": self.password,
        })
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json(), {"error": "workspace_owner_transfer_target_unverifiable"})
        self.membership.refresh_from_db()
        self.assertEqual(self.membership.role, "owner")
        membership.delete()
        self.sign_in("/login?ssoError=sso_workspace_not_allowed")
        self.assertFalse(user.workspace_memberships.exists())
        user.is_active = False
        user.save(update_fields=["is_active"])
        self.sign_in("/login?ssoError=sso_account_unavailable")
        self.assertEqual(guest.get("/api/me").status_code, 401)

    def test_contact_conflict_requires_explicit_authenticated_link_and_keeps_the_original_role(self):
        self.enable()
        self.server.claims = {"email": self.user.email.upper(), "email_verified": True}
        self.sign_in(CONFLICT)
        self.no_account()
        callback = self.approve(self.post(LINK, {"currentPassword": self.password}))
        self.assertIn("ssoNotice=linked", self.browser.get(callback)["Location"])
        self.assertEqual(self.sign_in().get("/api/me").json()["user"]["id"], str(self.user.pk))
        membership = WorkspaceMembership.objects.get()
        self.assertEqual((membership.pk, membership.role), (self.membership.pk, "owner"))
        self.assertEqual(get_user_model().objects.count(), 2)

    def test_approval_is_subject_bound_requires_a_new_login_and_redacts_audit_data(self):
        self.enable("approval")
        self.server.claims = {"name": "", "preferred_username": "PrivateLogin", "email": "alice@example.test"}
        self.sign_in(PENDING)
        row, = self.pending()
        self.assertEqual(row, {
            "id": row["id"], "providerId": "campus", "providerName": "Campus", "workspaceId": self.workspace.pk,
            "workspaceName": self.workspace.name, "loginName": "PrivateLogin", "displayName": "",
            "subjectHint": "••••lice", "createdAt": row["createdAt"], "expiresAt": row["expiresAt"],
        })
        self.sign_in(PENDING)
        self.assertEqual(self.pending(), [row])
        stale, callback = self.begin()
        self.assertEqual(self.decide(row["id"]), {"ok": True})
        self.assertEqual(self.pending(), [])
        grant = IdentityApplication.objects.get()
        self.assertEqual((grant.display_name, grant.login_name, grant.subject_hint), ("", "", ""))
        self.assertEqual(self.decide(row["id"], "reject", 409)["error"], "identity_application_unavailable")
        self.assertEqual(stale.get(callback)["Location"], ORIGIN + PENDING)
        self.sign_in(PENDING, account="bob")
        self.no_account()
        self.server.claims["email"] = self.user.email
        self.sign_in(CONFLICT)
        self.no_account()
        self.server.claims["email"] = "alice@example.test"
        guest, callback = self.begin()
        self.assertEqual(guest.get(callback)["Location"], ORIGIN + "/workspaces")
        self.assertIn("sso_state_invalid", guest.get(callback)["Location"])
        self.assertEqual(ExternalIdentity.objects.get().subject, "test-alice")
        approved = IdentityAuditEvent.objects.get(action="application_approved")
        self.assertEqual((approved.actor_id, approved.resource_id), (self.actor.pk, row["id"]))
        self.assertEqual(len(self.pending()), 1)
        recorded = str(list(IdentityAuditEvent.objects.values())) + str(list(IdentityApplication.objects.values()))
        self.assertNotIn("test-alice", recorded)
        self.assertNotIn("test-bob", recorded)
        self.assertNotIn("alice@example.test", recorded)
        self.assertNotIn("PrivateLogin", str(list(IdentityAuditEvent.objects.values())))

    def test_pending_decisions_enforce_admin_csrf_installation_and_exact_fields(self):
        self.enable("approval")
        self.sign_in(PENDING)
        row, = self.pending()
        path = f"{APPLICATIONS}/{row['id']}/decision"
        body = {"decision": "approve"}
        self.contract(Client().get(APPLICATIONS), "applications", 401)
        self.contract(self.browser.get(APPLICATIONS), "applications", 403)
        self.contract(self.admin.get(APPLICATIONS + "?providerId=campus"), "applications", 400)
        self.contract(Client().post(path, body, content_type="application/json"), DECISION, 401)
        self.contract(self.post(path, body, self.browser), DECISION, 403)
        self.contract(self.admin.post(path, body, content_type="application/json"), DECISION, 403)
        self.contract(self.post(path + "?role=owner", body, self.admin), DECISION, 400)
        for invalid in ({"decision": "approved"}, {"decision": "approve", "workspaceId": self.workspace.pk},
                        {"decision": "approve", "user_id": self.user.pk}, {"approve": True}):
            self.contract(self.post(path, invalid, self.admin), DECISION, 400)
        self.decide("bad-id", status=400)
        self.decide(str(uuid4()), status=404)
        with self.settings(INSTALL_MODE="web"):
            Installation.objects.update(status="pending", admin_id=None, workspace_id="")
            self.contract(self.admin.get(APPLICATIONS), "applications", 403)
            self.decide(row["id"], status=403)
            self.assertEqual(self.post(LOGIN, {}, Client(enforce_csrf_checks=True)).status_code, 403)
        self.no_account()
        self.assertEqual(IdentityApplication.objects.get().status, "pending")

    def test_rejection_expiry_and_revision_changes_never_grant_access(self):
        version = self.enable("approval")
        self.server.claims = {"name": ""}
        self.sign_in("/login?ssoError=sso_profile_invalid")
        self.server.claims = {"name": "test-alice", "preferred_username": "test-alice"}
        self.sign_in("/login?ssoError=sso_profile_invalid")
        self.assertEqual(self.pending(), [])
        self.server.claims = {}
        self.sign_in(PENDING)
        first, = self.pending()
        self.decide(first["id"], "reject")
        self.sign_in("/login?ssoError=sso_approval_rejected")
        self.assertEqual(self.pending(), [])
        IdentityApplication.objects.update(expires_at=timezone.now())
        self.sign_in(PENDING)
        second, = self.pending()
        self.assertNotEqual(first["id"], second["id"])
        IdentityApplication.objects.update(expires_at=timezone.now())
        self.decide(second["id"], status=409)
        self.sign_in(PENDING)
        third, = self.pending()
        self.decide(third["id"])
        IdentityApplication.objects.update(expires_at=timezone.now())
        self.sign_in(PENDING)
        current, = self.pending()
        self.decide(current["id"])
        version = self.toggle(self.toggle(version, False), True)
        self.sign_in(PENDING)
        current, = self.pending()
        self.edit(version=version, displayName="Updated")
        self.decide(current["id"], status=404)
        self.sign_in("/login?ssoError=sso_identity_unlinked")
        self.no_account()

    def test_trial_disabled_archived_or_rolled_back_attempt_leaves_no_account(self):
        version = self.enable()
        callback = self.approve(self.trial(version))
        self.assertIn("ssoNotice=verified", self.admin.get(callback)["Location"])
        guest, callback = self.begin()
        version = self.toggle(self.toggle(version, False), True)
        self.assertIn("sso_state_invalid", guest.get(callback)["Location"])
        with patch("app_core.identity.establish_login", side_effect=RuntimeError("synthetic failure")):
            self.sign_in("/login?ssoError=sso_authorization_failed")
        guest, callback = self.begin()
        Workspace.objects.filter(pk=self.workspace.pk).update(status="archived")
        self.assertIn("sso_workspace_not_allowed", guest.get(callback)["Location"])
        self.no_account()
        self.assertFalse(IdentityAuditEvent.objects.filter(action="account_provisioned").exists())

    def test_installation_and_revision_are_rechecked_after_verification(self):
        version = self.enable()
        verify = OAuthAdapter.verify

        def close_installation(adapter, request):
            principal = verify(adapter, request)
            Installation.objects.update(status="pending", admin_id=None, workspace_id="")
            return principal

        def change_mode(adapter, request):
            principal = verify(adapter, request)
            self.edit(version=version, provisioningMode="approval", targetWorkspaceId=self.workspace.pk)
            return principal

        with patch.object(OAuthAdapter, "verify", close_installation):
            self.sign_in("/login?ssoError=installation_required")
        Installation.objects.update(status="complete", admin_id=self.user.pk, workspace_id=self.workspace.pk)
        with patch.object(OAuthAdapter, "verify", change_mode):
            self.sign_in("/login?ssoError=sso_provider_changed")
        self.no_account()
        self.assertEqual(self.pending(), [])


@override_settings(WEB_ORIGIN=ORIGIN)
class ConcurrentProvisioningTests(ProvisioningFlow, TransactionTestCase):
    serialized_rollback = True

    def simultaneous_sign_ins(self, expected):
        attempts = [self.begin(), self.begin()]
        ready = Barrier(2, timeout=15)
        verify = OAuthAdapter.verify

        def overlap(adapter, request):
            principal = verify(adapter, request)
            ready.wait()
            return principal

        def finish(attempt):
            browser, callback = attempt
            try:
                return browser.get(callback)["Location"]
            finally:
                connections.close_all()

        with patch.object(OAuthAdapter, "verify", overlap), ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(list(pool.map(finish, attempts)), [ORIGIN + expected] * 2)
        return [browser for browser, _ in attempts]

    def test_simultaneous_first_logins_share_only_one_account_binding_and_membership(self):
        self.enable()
        browsers = self.simultaneous_sign_ins("/workspaces")
        identity = ExternalIdentity.objects.get()
        self.assertEqual([browser.get("/api/me").json()["user"]["id"] for browser in browsers],
                         [str(identity.user_id)] * 2)
        self.assertEqual(get_user_model().objects.count(), 3)
        self.assertEqual(identity.user.workspace_memberships.get().role, "member")
        self.assertEqual(IdentityAuditEvent.objects.filter(action="account_provisioned").count(), 1)

    def test_simultaneous_applications_share_one_pending_request_without_membership(self):
        self.enable("approval")
        for browser in self.simultaneous_sign_ins(PENDING):
            self.assertEqual(browser.get("/api/me").status_code, 401)
        row, = self.pending()
        application = IdentityApplication.objects.get()
        self.assertEqual((str(application.pk), application.status), (row["id"], "pending"))
        submitted = IdentityAuditEvent.objects.get(action="application_submitted")
        self.assertEqual((submitted.resource_id, submitted.workspace_id), (row["id"], self.workspace.pk))
        self.no_account()

    def test_simultaneous_approval_and_rejection_commit_one_audited_decision(self):
        self.enable("approval")
        self.sign_in(PENDING)
        row, = self.pending()
        get_user_model().objects.filter(pk=self.user.pk).update(is_superuser=True)
        reviewers = [("approve", self.admin, self.actor.pk), ("reject", self.browser, self.user.pk)]
        ready = Barrier(2, timeout=15)

        def overlap(request, application_id, decision):
            ready.wait()
            return decide_application(request, application_id, decision)

        def submit(reviewer):
            decision, browser, _ = reviewer
            try:
                return self.post(f"{APPLICATIONS}/{row['id']}/decision", {"decision": decision}, browser)
            finally:
                connections.close_all()

        with patch("app_core.http.identity_providers.decide_application", overlap), ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(submit, reviewers))
        statuses = [response.status_code for response in responses]
        self.assertCountEqual(statuses, [200, 409])
        winner, loser = statuses.index(200), statuses.index(409)
        self.assertEqual(self.contract(responses[winner], DECISION), {"ok": True})
        self.assertEqual(self.contract(responses[loser], DECISION, 409), {"error": "identity_application_unavailable"})
        status = "approved" if reviewers[winner][0] == "approve" else "rejected"
        self.assertEqual(self.pending(), [])
        self.assertEqual(IdentityApplication.objects.get().status, status)
        event = IdentityAuditEvent.objects.get(action__in=["application_approved", "application_rejected"])
        self.assertEqual((event.action, event.actor_id, event.resource_id, event.outcome),
                         ("application_" + status, reviewers[winner][2], row["id"], "success"))
        stale = IdentityAuditEvent.objects.get(action="application_decision", outcome="rejected")
        self.assertEqual((stale.actor_id, stale.reason_code), (reviewers[loser][2], "identity_application_unavailable"))
        self.no_account()
        if status == "approved":
            guest = self.sign_in()
            identity = ExternalIdentity.objects.get()
            self.assertEqual(guest.get("/api/me").json()["user"]["id"], str(identity.user_id))
            self.assertEqual(identity.user.workspace_memberships.get().role, "member")
        else:
            self.sign_in("/login?ssoError=sso_approval_rejected")
            self.no_account()

    def test_invitation_acceptance_during_oauth_does_not_merge_the_account_or_role(self):
        self.enable()
        email = "invitee@example.test"
        self.server.claims = {"email": email.upper()}
        invite = self.post(f"/api/workspaces/{self.workspace.pk}/invitations", {"email": email, "role": "admin"})
        token = parse_qs(urlsplit(invite.json()["inviteUrl"]).fragment)["token"][0]
        self.sign_in(CONFLICT)
        self.assertEqual(WorkspaceInvitation.objects.get().status, "pending")
        verify = OAuthAdapter.verify
        accepted = []

        def accept(adapter, request):
            principal = verify(adapter, request)
            result = self.post("/api/invitations/accept", {
                "token": token, "name": "Test Alice", "password": self.password,
            }, Client(enforce_csrf_checks=True))
            accepted.append(result.status_code)
            return principal

        with patch.object(OAuthAdapter, "verify", accept):
            self.sign_in(CONFLICT)
        self.assertEqual(accepted, [200])
        self.assertFalse(ExternalIdentity.objects.exists())
        self.assertEqual(get_user_model().objects.get(email=email).workspace_memberships.get().role, "admin")

    def test_logout_during_exchange_prevents_application_or_registration(self):
        self.enable("approval")
        guest, callback = self.begin()
        other = Client(enforce_csrf_checks=True)
        other.cookies = deepcopy(guest.cookies)
        verify = OAuthAdapter.verify
        logged_out = []

        def logout(adapter, request):
            principal = verify(adapter, request)
            logged_out.append(self.post("/api/logout", {}, other).status_code)
            return principal

        with patch.object(OAuthAdapter, "verify", logout):
            self.assertIn("sso_state_invalid", guest.get(callback)["Location"])
        self.assertEqual(logged_out, [200])
        self.assertEqual(self.pending(), [])
        self.no_account()


class IdentityApplicationMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_existing_managed_revisions_keep_exact_bytes_and_default_to_link_only(self):
        previous = [("app_core", "0093_managed_identity_providers")]
        data = {
            "clientId": "client", "authorizeUrl": "https://id.example.test/authorize",
            "tokenUrl": "https://id.example.test/token", "userinfoUrl": "https://id.example.test/userinfo",
            "logoutUrl": None, "displayName": "Old", "scope": "", "subjectField": "sub",
            "displayNameField": "name", "tokenEndpointAuthMethod": "client_secret_basic",
            "sessionLifetimeSeconds": None, "workspaceIds": ["workspace"], "showLoginButton": True,
            "clientSecretRef": "school",
        }
        fields = [data[k] for k in ("clientId", "authorizeUrl", "tokenUrl", "userinfoUrl", "subjectField")]
        fingerprint = hashlib.sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()
        revision = hashlib.sha256(json.dumps(["campus", data], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        with isolated_migration_database(previous, route_current_models=True) as db:
            old = MigrationExecutor(db).loader.project_state(previous).apps
            provider = old.get_model("app_core", "IdentityProviderRegistration").objects.create(
                provider_id="campus", protocol="oauth2", owner="database", fingerprint=fingerprint)
            old.get_model("app_core", "IdentityProviderRevision").objects.create(revision=revision, provider=provider)
            old.get_model("app_core", "IdentityProviderConfiguration").objects.create(
                revision_id=revision, provider=provider, configuration=data)
            existing = old.get_model("auth", "User").objects.create(username="local-account")
            old.get_model("app_core", "ExternalIdentity").objects.create(
                provider_id=provider.pk, provider_name="Old", user_id=existing.pk,
                subject="existing-subject", provider_fingerprint=fingerprint)
            old.get_model("app_core", "SsoAuthorizationAttempt").objects.create(
                provider_id=provider.pk, provider_revision=revision, provider_fingerprint=fingerprint,
                state_digest="a" * 64, session_digest="b" * 64, purpose="login", return_to="/",
                expires_at=timezone.now() + timedelta(minutes=5))
            # Test the historical guards before the irreversible work retirement.
            approval = MigrationExecutor(db).migrate([("app_core", "0095_identity_approval_time")]).apps
            bindings = approval.get_model("app_core", "ExternalIdentity").objects
            configs = approval.get_model("app_core", "IdentityProviderConfiguration").objects
            bindings.update(approved_at=timezone.now())
            with self.assertRaisesRegex(RuntimeError, "Cannot discard identity approval times"):
                MigrationExecutor(db).migrate([("app_core", "0094_identity_applications")])
            bindings.update(approved_at=None)
            configs.update(configuration={**data, "provisioningMode": "approval", "targetWorkspaceId": "workspace"})
            with self.assertRaisesRegex(RuntimeError, "Cannot discard identity applications"):
                MigrationExecutor(db).migrate(previous)
            configs.update(configuration=data)

            migrate_current(db)
            apps = migrate_current(db)
            source, config, _ = next(saved_configurations())
            self.assertEqual((source.revision, config.provisioning_mode, config.target_workspace_id),
                             (revision, "linkOnly", None))
            self.assertEqual(config.revision_data(), data)
            binding = ExternalIdentity.objects.get()
            self.assertEqual((binding.user_id, binding.approved_at), (existing.pk, None))
            self.assertEqual(apps.get_model("app_core", "SsoAuthorizationAttempt").objects.get().provider_revision,
                             revision)
            self.assertFalse(IdentityApplication.objects.exists())
