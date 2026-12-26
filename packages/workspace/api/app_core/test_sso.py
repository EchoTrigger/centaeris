from copy import deepcopy
import json
import logging
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.db import connections
from django.test import Client, TestCase, TransactionTestCase, override_settings

from app_core.models import (
    ExternalIdentity, IdentityAuditEvent, IdentityProviderRegistration, IdentityProviderRevision,
    Installation, SsoAuthorizationAttempt, Workspace, WorkspaceMembership,
)
from app_core.oauth_testing import oauth_configuration, oauth_server


class BrowserFlow:
    password = "Test-only-current-passphrase!2026"

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="sso-owner@example.test", email="sso-owner@example.test", password=self.password,
        )
        self.workspace = Workspace.objects.create(name="Existing workspace", createdBy=self.user)
        self.membership = WorkspaceMembership.objects.create(workspace=self.workspace, user=self.user, role="owner")
        Installation.objects.update_or_create(
            pk=1, defaults={"status": "complete", "admin_id": self.user.pk, "workspace_id": self.workspace.pk},
        )
        self.browser = Client(enforce_csrf_checks=True)
        self.browser.force_login(self.user)

    def post(self, path, body, browser=None):
        browser = browser or self.browser
        csrf = browser.get("/api/csrf").json()["csrfToken"]
        return browser.post(path, json.dumps(body), content_type="application/json", HTTP_X_CSRFTOKEN=csrf)

    def approve(self, response, *, account="alice", cancel=False):
        self.assertEqual(response.status_code, 200, response.content)
        target = response.json()["authorizationUrl"]
        params = parse_qs(urlsplit(target).query)
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertNotIn("synthetic-test-only-secret", target)
        external = requests.get(target, params={"cancel": "1"} if cancel else {"account": account},
            allow_redirects=False, timeout=5)
        self.assertEqual(external.status_code, 302, external.content)
        url = urlsplit(external.headers["Location"])
        return url.path + "?" + url.query


class ExternalLoginTests(BrowserFlow, TestCase):
    def test_disabled_sso_has_no_public_providers_and_preserves_local_login(self):
        response = self.browser.get("/api/sso/providers")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"providers": []})
        anonymous = Client(enforce_csrf_checks=True)
        response = self.post("/api/login", {"email": self.user.username, "password": self.password}, anonymous)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["user"]["id"], str(self.user.pk))

    def test_account_identity_listing_requires_login(self):
        response = Client().get("/api/account/external-identities")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "authentication_required"})

    def test_unknown_callback_fails_without_reflecting_provider_input(self):
        response = self.browser.get("/api/sso/missing/callback?error_description=untrusted-value")
        self.assertEqual(response.status_code, 302)
        target = urlsplit(response["Location"])
        self.assertEqual(target.path, "/login")
        self.assertNotIn("untrusted-value", response["Location"])
        self.assertEqual(parse_qs(target.query)["ssoError"], ["sso_provider_unavailable"])


@override_settings(WEB_ORIGIN="http://testserver", DEBUG=True, SSO_ALLOW_INSECURE_HTTP=True)
class OAuthBindingFlowTests(BrowserFlow, TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.provider = cls.enterClassContext(oauth_server())

    def setUp(self):
        super().setUp()
        self.configuration = oauth_configuration(self.provider)

    def configured(self):
        return override_settings(SSO_PROVIDERS=[self.configuration])

    def start_link(self, browser=None, **changes):
        return self.post("/api/account/external-identities/test-oauth/link",
            {"currentPassword": self.password, "returnTo": "/settings/security", **changes}, browser)

    def bind(self, browser=None, **kwargs):
        browser = browser or self.browser
        return browser.get(self.approve(self.start_link(browser), **kwargs))

    def test_full_http_binding_and_login_preserve_original_user(self):
        workspace, membership = self.workspace, self.membership
        with self.configured():
            self.assertEqual(self.browser.get("/api/sso/providers").json(),
                {"providers": [{"id": "test-oauth", "displayName": "Test OAuth"}]})
            original = self.browser.get("/api/me").json()
            result = self.bind()
            self.assertEqual(result.status_code, 302)
            self.assertIn("ssoNotice=linked", result["Location"])
            identities = self.browser.get("/api/account/external-identities").json()
            self.assertEqual(identities["providers"][0]["identity"]["displayName"], "Test Alice")
            self.assertNotIn("synthetic-test-only-secret", json.dumps(identities))
            self.assertEqual(self.browser.get("/api/me").json(), original)
            self.post("/api/logout", {})
            callback = self.approve(self.post("/api/sso/test-oauth/login", {"returnTo": "/workspaces"}))
            result = self.browser.get(callback)
            self.assertEqual(result["Location"], "http://testserver/workspaces")
            self.assertFalse(original["user"]["isExternalLogin"])
            self.assertEqual(self.browser.get("/api/me").json(), {"user": original["user"] | {"isExternalLogin": True}})
            self.assertEqual(get_user_model().objects.count(), 1)
            membership.refresh_from_db()
            self.assertEqual((membership.user_id, membership.role, workspace.createdBy_id),
                (self.user.pk, "owner", self.user.pk))
            self.assertNotIn("access_token", json.dumps(dict(self.browser.session)))

    def test_link_requires_password_csrf_and_exact_request_fields(self):
        with self.configured():
            self.assertEqual(self.start_link(currentPassword="wrong").status_code, 403)
            self.assertEqual(self.start_link(unknown=True).status_code, 400)
            no_csrf = Client(enforce_csrf_checks=True)
            no_csrf.force_login(self.user)
            self.assertEqual(no_csrf.post("/api/account/external-identities/test-oauth/link",
                json.dumps({"currentPassword": self.password}), content_type="application/json").status_code, 403)

    def test_callback_is_one_time_and_bound_to_original_browser(self):
        with self.configured():
            callback = self.approve(self.start_link())
            other = Client()
            other.force_login(self.user)
            self.assertIn("sso_state_invalid", other.get(callback)["Location"])
            self.assertIn("ssoNotice=linked", self.browser.get(callback)["Location"])
            self.assertIn("sso_state_invalid", self.browser.get(callback)["Location"])

    def test_cancelled_and_tampered_callbacks_do_not_bind(self):
        with self.configured():
            self.assertIn("sso_cancelled", self.bind(cancel=True)["Location"])
            callback = self.approve(self.start_link())
            self.assertIn("sso_state_invalid", self.browser.get(callback.replace("state=", "state=wrong"))["Location"])
            identity = self.browser.get("/api/account/external-identities").json()["providers"][0]["identity"]
            self.assertIsNone(identity)

    def test_existing_identity_cannot_be_claimed_by_another_local_user(self):
        with self.configured():
            self.bind()
            other_user = get_user_model().objects.create_user(username="other@example.test", password=self.password)
            other = Client(enforce_csrf_checks=True)
            other.force_login(other_user)
            result = self.bind(other)
            self.assertIn("sso_identity_conflict", result["Location"])
            self.assertIsNone(other.get("/api/account/external-identities").json()["providers"][0]["identity"])

    def test_unbound_external_identity_does_not_create_an_account(self):
        with self.configured():
            anonymous = Client(enforce_csrf_checks=True)
            start = self.post("/api/sso/test-oauth/login", {"returnTo": "/"}, anonymous)
            result = anonymous.get(self.approve(start))
            self.assertIn("sso_identity_unlinked", result["Location"])
            self.assertEqual(anonymous.get("/api/me").status_code, 401)
            self.assertEqual(get_user_model().objects.count(), 1)

    def test_logout_during_link_and_password_change_invalidate_pending_link(self):
        with self.configured():
            callback = self.approve(self.start_link())
            self.post("/api/logout", {})
            self.assertIn("sso_state_invalid", self.browser.get(callback)["Location"])
            self.browser.force_login(self.user)
            callback = self.approve(self.start_link())
            self.user.set_password("Changed-test-only-passphrase!2027")
            self.user.save(update_fields=["password"])
            self.assertIn("sso_state_invalid", self.browser.get(callback)["Location"])

    def test_external_redirects_are_rejected(self):
        with self.configured():
            for value in ["https://untrusted.example/", "//untrusted.example/", "/\\untrusted.example/", "//["]:
                with self.subTest(value=value):
                    self.assertEqual(self.start_link(returnTo=value).status_code, 400)

    def test_expired_attempt_and_disabled_account_cannot_login(self):
        from datetime import timedelta
        from django.utils import timezone
        with self.configured():
            callback = self.approve(self.start_link())
            SsoAuthorizationAttempt.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
            self.assertIn("sso_state_invalid", self.browser.get(callback)["Location"])
            self.bind()
            self.post("/api/logout", {})
            callback = self.approve(self.post("/api/sso/test-oauth/login", {}))
            self.user.is_active = False
            self.user.save(update_fields=["is_active"])
            self.assertIn("sso_account_unavailable", self.browser.get(callback)["Location"])
            self.assertEqual(self.browser.get("/api/me").status_code, 401)

    def test_unlink_rejects_wrong_password_and_revokes_external_sessions(self):
        with self.configured():
            self.bind()
            identity_id = self.browser.get("/api/account/external-identities").json()["providers"][0]["identity"]["id"]
            external = Client(enforce_csrf_checks=True)
            external.get(self.approve(self.post("/api/sso/test-oauth/login", {}, external)))
            self.assertEqual(external.get("/api/me").status_code, 200)
            path = f"/api/account/external-identities/{identity_id}/unlink"
            self.assertEqual(self.post(path, {"currentPassword": "wrong"}).status_code, 403)
            self.assertEqual(self.post(path, {"currentPassword": self.password}).status_code, 200)
            self.assertEqual(self.browser.get("/api/me").status_code, 200)
            self.assertEqual(external.get("/api/me").status_code, 401)

    def test_changed_provider_registration_does_not_reuse_existing_binding(self):
        with self.configured():
            self.bind()
            self.post("/api/logout", {})
            self.configuration["authorizeUrl"] += "?realm=different"
            response = self.post("/api/sso/test-oauth/login", {})
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json(), {"error": "sso_provider_changed"})
            self.assertEqual(self.browser.get("/api/me").status_code, 401)

    def test_secret_rotation_and_label_changes_preserve_login_and_reuse_revisions(self):
        with self.configured():
            self.bind()
            original = ExternalIdentity.objects.get()
            revision = IdentityProviderRevision.objects.get().pk
            self.post("/api/logout", {})
            rotated = "rotated-private-secret"
            with patch.object(self.provider, "client_secret", rotated):
                self.configuration["clientSecret"] = rotated
                self.browser.get(self.approve(self.post("/api/sso/test-oauth/login", {})))
                self.assertEqual(self.browser.get("/api/me").json()["user"]["id"], str(self.user.pk))
                self.assertEqual(IdentityProviderRevision.objects.get().pk, revision)
                self.configuration["displayName"] = "New display label"
                self.assertEqual(self.browser.get("/api/me").status_code, 200)
                for _ in range(2):
                    self.post("/api/logout", {})
                    self.browser.get(self.approve(self.post("/api/sso/test-oauth/login", {})))
                    self.assertEqual(self.browser.session["externalIdentityId"], original.pk)
            self.assertEqual(IdentityProviderRegistration.objects.get().fingerprint, original.provider_fingerprint)
            self.assertEqual(IdentityProviderRevision.objects.count(), 2)
            self.assertEqual(IdentityAuditEvent.objects.filter(action="provider_revision_observed").count(), 2)
            self.assertEqual(ExternalIdentity.objects.get().user_id, self.user.pk)
            self.assertEqual(WorkspaceMembership.objects.get().role, "owner")
            self.assertNotIn(rotated, str(list(IdentityAuditEvent.objects.values())))

    def test_removal_and_last_unlink_never_release_a_provider_namespace(self):
        with self.configured():
            self.bind()
            identity = ExternalIdentity.objects.get()
        account = self.browser.get("/api/account/external-identities").json()
        self.assertFalse(account["providers"][0]["enabled"])
        path = f"/api/account/external-identities/{identity.pk}/unlink"
        self.assertEqual(self.post(path, {"currentPassword": self.password}).status_code, 200)
        self.assertFalse(ExternalIdentity.objects.exists())
        self.configuration["subjectField"] = "new_subject"
        with self.configured():
            denied = self.start_link()
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(denied.json(), {"error": "sso_provider_changed"})
            self.assertEqual(IdentityProviderRegistration.objects.get().fingerprint, identity.provider_fingerprint)
            self.assertFalse(SsoAuthorizationAttempt.objects.filter(consumed_at__isnull=True).exists())
            self.assertFalse(ExternalIdentity.objects.exists())

    def test_equal_subject_and_email_from_two_providers_never_merge_accounts(self):
        def add_email(profile):
            return {**profile, "email": self.user.email}

        with oauth_server("other", userinfo=add_email) as other, self.settings(
            SSO_PROVIDERS=[self.configuration, oauth_configuration(other, "other")],
        ):
            self.bind()
            second = Client(enforce_csrf_checks=True)
            callback = self.approve(self.post("/api/sso/other/login", {}, second))
            self.assertIn("sso_identity_unlinked", second.get(callback)["Location"])
            self.assertEqual(get_user_model().objects.count(), 1)
            self.assertEqual(WorkspaceMembership.objects.count(), 1)
            user = get_user_model().objects.create_user(username="other", password=self.password)
            second.force_login(user)
            link = self.post("/api/account/external-identities/other/link", {"currentPassword": self.password}, second)
            self.assertIn("ssoNotice=linked", second.get(self.approve(link))["Location"])
            self.post("/api/logout", {}, second)
            second.get(self.approve(self.post("/api/sso/other/login", {}, second)))
            self.assertEqual(second.get("/api/me").json()["user"]["id"], str(user.pk))
            self.assertEqual(dict(ExternalIdentity.objects.filter(subject="test-alice").values_list(
                "provider_id", "user_id")), {"test-oauth": self.user.pk, "other": user.pk})
            self.assertEqual(WorkspaceMembership.objects.count(), 1)

    def sign_in_externally(self):
        self.bind()
        browser = Client(enforce_csrf_checks=True)
        browser.get(self.approve(self.post("/api/sso/test-oauth/login", {}, browser)))
        return browser, browser.session["externalIdentityId"]

    def unlink_from_local_browser(self, identity_id):
        path = f"/api/account/external-identities/{identity_id}/unlink"
        self.assertEqual(self.post(path, {"currentPassword": self.password}).status_code, 200)

    def test_password_login_replaces_external_login_and_invalidates_earlier_pending_links(self):
        with oauth_server("other") as other, self.settings(
            SSO_PROVIDERS=[self.configuration, oauth_configuration(other, "other")],
        ):
            browser, identity_id = self.sign_in_externally()
            callback = self.approve(self.post("/api/account/external-identities/other/link",
                                              {"currentPassword": self.password}, browser))
            account = {"email": self.user.username, "password": self.password}
            self.assertEqual(self.post("/api/login", account, browser).status_code, 200)
            self.unlink_from_local_browser(identity_id)
            self.assertEqual(browser.get("/api/me").status_code, 200)
            self.assertIn("ssoError=sso_state_invalid", browser.get(callback)["Location"])
            self.assertFalse(ExternalIdentity.objects.exists())

    def test_revoked_login_cannot_finish_another_link_or_exchange_its_code(self):
        with oauth_server("other") as other, self.settings(
            SSO_PROVIDERS=[self.configuration, oauth_configuration(other, "other")],
        ):
            browser, identity_id = self.sign_in_externally()
            callback = self.approve(self.post("/api/account/external-identities/other/link",
                                              {"currentPassword": self.password}, browser))
            self.unlink_from_local_browser(identity_id)
            result = browser.get(callback)
            self.assertIn("ssoError=sso_state_invalid", result["Location"])
            self.assertIn(parse_qs(urlsplit(callback).query)["code"][0], other.codes)
            rejected = IdentityAuditEvent.objects.get(action="link", provider_id="other")
            self.assertEqual((rejected.outcome, rejected.reason_code), ("rejected", "sso_state_invalid"))
            self.assertEqual(rejected.request_id, IdentityAuditEvent.objects.get(
                action="link_started", provider_id="other",
            ).request_id)
            self.assertFalse(ExternalIdentity.objects.exists())
            self.assertEqual(browser.get("/api/me").status_code, 401)
            self.assertEqual(self.browser.get("/api/me").status_code, 200)

    def test_login_source_changed_during_profile_fetch_cannot_authorize_another_link(self):
        def change_source(profile):
            self.configuration["subjectField"] = "different.subject"
            return profile

        with oauth_server("other", userinfo=change_source) as other, self.settings(
            SSO_PROVIDERS=[self.configuration, oauth_configuration(other, "other")],
        ):
            browser, identity_id = self.sign_in_externally()
            callback = self.approve(self.post("/api/account/external-identities/other/link",
                                              {"currentPassword": self.password}, browser))
            result = browser.get(callback)
            self.assertIn("ssoError=sso_state_invalid", result["Location"])
            self.assertEqual(ExternalIdentity.objects.get().pk, identity_id)
            self.configuration["subjectField"] = "sub"
            self.assertEqual(browser.get("/api/me").status_code, 401)
            self.assertTrue(IdentityAuditEvent.objects.filter(
                action="session", identity_id=identity_id, reason_code="sso_provider_changed",
            ).exists())
            self.assertFalse(IdentityAuditEvent.objects.filter(
                action="link", provider_id="other", outcome="success").exists())

    def test_revoked_external_session_cannot_accept_an_existing_account_invitation(self):
        owner = get_user_model().objects.create_user(username="other@example.test")
        workspace = Workspace.objects.create(name="Other workspace", createdBy=owner)
        WorkspaceMembership.objects.create(workspace=workspace, user=owner, role="owner")
        inviter = Client(enforce_csrf_checks=True)
        inviter.force_login(owner)
        issued = self.post(f"/api/workspaces/{workspace.pk}/invitations",
                           {"email": self.user.email, "role": "member"}, inviter)
        token = parse_qs(urlsplit(issued.json()["inviteUrl"]).fragment)["token"][0]
        path = "/api/invitations/accept"
        with self.configured():
            browser, identity_id = self.sign_in_externally()
            self.unlink_from_local_browser(identity_id)
            result = self.post(path, {"token": token}, browser)
            self.assertEqual(result.status_code, 401)
            self.assertEqual(result.json(), {"error": "invitation_login_required"})
            self.assertFalse(WorkspaceMembership.objects.filter(user=self.user, workspace=workspace).exists())
            self.assertEqual(browser.get("/api/me").status_code, 401)
            self.assertEqual(self.post(path, {"token": token}).status_code, 200)
            self.assertTrue(WorkspaceMembership.objects.filter(user=self.user, workspace=workspace).exists())

    def test_pending_installation_blocks_start_and_existing_callback_in_both_modes(self):
        with self.configured():
            callback = self.approve(self.start_link())
            Installation.objects.update(status="pending", admin_id=None, workspace_id="")
            for mode in ("web", "automation"):
                with self.subTest(mode=mode), self.settings(INSTALL_MODE=mode):
                    start = self.post("/api/sso/test-oauth/login", {}, Client(enforce_csrf_checks=True))
                    self.assertEqual(start.status_code, 403)
                    self.assertEqual(start.json(), {"error": "installation_required"})
                    result = self.browser.get(callback)
                    if mode == "web":
                        self.assertEqual(result.status_code, 403)
                    else:
                        self.assertIn("ssoError=installation_required", result["Location"])
            self.assertEqual(get_user_model().objects.count(), 1)
            self.assertEqual(WorkspaceMembership.objects.count(), 1)
            self.assertFalse(ExternalIdentity.objects.exists())

    def test_link_login_and_unlink_audit_only_server_ids_and_fixed_results(self):
        with self.configured():
            rejected = self.start_link(currentPassword="incorrect-private-password")
            self.assertEqual(rejected.status_code, 403)
            cancelled = self.bind(cancel=True)
            self.assertIn("sso_cancelled", cancelled["Location"])
            callback = self.approve(self.start_link())
            self.browser.get(callback)
            self.browser.get(callback)
            identity = ExternalIdentity.objects.get()
            external = Client(enforce_csrf_checks=True)
            external.get(self.approve(self.post("/api/sso/test-oauth/login", {}, external)))
            path = f"/api/account/external-identities/{identity.pk}/unlink"
            self.assertEqual(self.post(path, {"currentPassword": self.password}, external).json(),
                             {"ok": True, "signedOut": True})
            self.assertEqual(external.get("/api/me").status_code, 401)
            self.assertFalse(ExternalIdentity.objects.exists())
        events = IdentityAuditEvent.objects.all()
        failed = set(events.filter(outcome="rejected").values_list("reason_code", flat=True))
        self.assertEqual(failed, {"account_current_password_invalid", "sso_cancelled", "sso_state_invalid"})
        for action in ("link", "login", "unlink"):
            event = events.get(action=action, outcome="success")
            self.assertEqual((event.user_id, event.identity_id, event.provider_id, event.resource_id),
                             (self.user.pk, identity.pk, "test-oauth", identity.pk))
            if action != "unlink":
                start = events.get(action=action + "_started", request_id=event.request_id)
                self.assertEqual(event.revision, start.revision)
                self.assertEqual(event.revision, IdentityProviderRevision.objects.get().pk)
            else:
                self.assertEqual(event.actor_id, self.user.pk)
        encoded = str(list(events.values()))
        params = parse_qs(urlsplit(callback).query)
        for private in (self.password, "incorrect-private-password", self.user.email, identity.subject,
                        identity.display_name, self.configuration["clientSecret"], self.configuration["tokenUrl"],
                        params["state"][0], params["code"][0]):
            self.assertNotIn(private, encoded)

    def test_failed_audit_write_rolls_back_binding_and_leaves_a_safe_failure(self):
        original = IdentityAuditEvent.save

        def fail_link(event, *args, **kwargs):
            if event.action == "link" and event.outcome == "success":
                raise RuntimeError("sensitive upstream failure")
            return original(event, *args, **kwargs)

        with self.configured(), patch.object(IdentityAuditEvent, "save", fail_link):
            callback = self.approve(self.start_link())
            response = self.browser.get(callback)
            self.assertIn("ssoError=sso_authorization_failed", response["Location"])
            self.assertNotIn("sensitive", response["Location"])
            self.assertFalse(ExternalIdentity.objects.exists())
            failed = IdentityAuditEvent.objects.get(action="link")
            self.assertEqual((failed.outcome, failed.reason_code), ("rejected", "sso_authorization_failed"))
            self.assertIn("sso_state_invalid", self.browser.get(callback)["Location"])

    def test_http_contracts_cover_success_csrf_auth_and_rejected_field_names(self):
        from api.ninja_api import api
        from jsonschema import Draft202012Validator

        schema = api.get_openapi_schema()

        def check(response, path, method, status):
            self.assertEqual(response.status_code, status)
            operation = schema["paths"][path][method]
            definitions = {str(code): value for code, value in operation["responses"].items()}
            body = definitions[str(status)]["content"]["application/json"]["schema"]
            Draft202012Validator({**body, "components": schema["components"]}).validate(response.json())
            return response

        login = "/api/sso/{provider_id}/login"
        link = "/api/account/external-identities/{provider_id}/link"
        account = "/api/account/external-identities"
        unlink = account + "/{identity_id}/unlink"
        anonymous = Client(enforce_csrf_checks=True)
        with self.configured():
            check(anonymous.get("/api/sso/providers"), "/api/sso/providers", "get", 200)
            check(anonymous.get(account), account, "get", 401)
            path = login.format(provider_id="test-oauth")
            check(anonymous.post(path, {}, content_type="application/json"), login, "post", 403)
            check(self.post(path, {"return_to": "/"}, anonymous), login, "post", 400)
            check(self.post(path, {}, anonymous), login, "post", 200)
            check(self.post(path, {}), login, "post", 409)
            check(self.post("/api/sso/missing/login", {}, anonymous), login, "post", 404)
            check(self.start_link(anonymous), link, "post", 401)
            check(self.start_link(current_password="unused"), link, "post", 400)
            check(self.start_link(currentPassword="invalid"), link, "post", 403)
            self.browser.get(self.approve(check(self.start_link(), link, "post", 200)))
            linked = check(self.browser.get(account), account, "get", 200).json()
            path = unlink.format(identity_id=linked["providers"][0]["identity"]["id"])
            check(self.post(path, {"current_password": self.password}), unlink, "post", 400)
            check(self.post(path, {"currentPassword": "invalid"}), unlink, "post", 403)
            check(self.post(path, {"currentPassword": self.password}), unlink, "post", 200)
            check(self.post(path, {"currentPassword": self.password}), unlink, "post", 404)

    def test_changed_configuration_consumes_the_original_attempt_before_rejecting(self):
        with self.configured():
            callback = self.approve(self.start_link())
            self.configuration["displayNameField"] = "changed.label"
            result = self.browser.get(callback)
            self.assertIn("ssoError=sso_provider_changed", result["Location"])
            self.configuration["displayNameField"] = "name"
            self.assertIn("ssoError=sso_state_invalid", self.browser.get(callback)["Location"])
            self.assertFalse(ExternalIdentity.objects.exists())
            self.assertIn(parse_qs(urlsplit(callback).query)["code"][0], self.provider.codes)

    def test_upstream_failure_and_unknown_callback_have_no_sensitive_audit_fields(self):
        with self.configured():
            self.configuration["userinfoUrl"] = self.configuration["userinfoUrl"].replace(
                "/userinfo", "/missing?private=unsafe-upstream-query")
            callback = self.approve(self.start_link())
            with self.assertLogs("urllib3.connectionpool", level="DEBUG") as logs:
                result = self.browser.get(callback)
                logging.getLogger("urllib3.connectionpool").debug("unrelated request")
            self.assertIn("unrelated request", str(logs.output))
            self.assertNotIn("unsafe-upstream-query", str(logs.output))
            self.assertIn("ssoError=sso_authorization_failed", result["Location"])
            self.assertFalse(ExternalIdentity.objects.exists())
            unknown = self.browser.get("/api/sso/untrusted-route/callback?error_description=unsafe-text")
            recorded = str(list(IdentityAuditEvent.objects.values())) + result["Location"] + unknown["Location"]
            for private in ("unsafe-upstream-query", "untrusted-route", "unsafe-text", self.configuration["clientSecret"]):
                self.assertNotIn(private, recorded)

    def test_verified_identity_accepts_only_configured_fields(self):
        from dataclasses import FrozenInstanceError
        from app_core.identity_contract import SsoRejected
        from app_core.oauth_adapter import verified_profile
        from app_core.sso_config import validate_providers

        provider = validate_providers([self.configuration], allow_insecure_http=True)[0]
        profile = {"sub": "private-id", "name": "Private Name", "email": "private@example.test",
                   "groups": ["owner"], "sid": "untrusted-session", "isSuperuser": True}
        principal = verified_profile(provider, profile)
        self.assertEqual((principal.provider_id, principal.subject, principal.display_name),
                         ("test-oauth", "private-id", "Private Name"))
        self.assertEqual(principal.capabilities, {"login", "link"})
        self.assertEqual(principal.attributes, ())
        self.assertIsNone(principal.upstream_session_id)
        self.assertNotIn("private-id", repr(principal))
        self.assertNotIn("Private Name", repr(principal))
        with self.assertRaises(FrozenInstanceError):
            principal.subject = "substitution"
        for invalid in (None, True, False, 1.25, [], {}, " ", "x" * 256, "a\x00b"):
            with self.subTest(invalid=invalid), self.assertRaises(SsoRejected) as rejected:
                verified_profile(provider, {**profile, "sub": invalid})
            self.assertEqual(rejected.exception.code, "sso_profile_invalid")


@override_settings(WEB_ORIGIN="http://testserver", DEBUG=True, SSO_ALLOW_INSECURE_HTTP=True)
class ConcurrentBrowserLogoutTests(BrowserFlow, TransactionTestCase):
    serialized_rollback = True

    def test_logging_out_while_fetching_the_profile_prevents_binding(self):
        another_tab = Client(enforce_csrf_checks=True)
        logout_status = []

        def logout_before_response(profile):
            try:
                logout_status.append(self.post("/api/logout", {}, another_tab).status_code)
                return profile
            finally:
                connections.close_all()

        with oauth_server(userinfo=logout_before_response) as provider, self.settings(
            SSO_PROVIDERS=[oauth_configuration(provider)],
        ):
            start = self.post("/api/account/external-identities/test-oauth/link",
                              {"currentPassword": self.password})
            another_tab.cookies = deepcopy(self.browser.cookies)
            result = self.browser.get(self.approve(start))
            self.assertEqual(logout_status, [200])
            self.assertEqual(result.status_code, 302)
            self.assertIn("ssoError=sso_state_invalid", result["Location"])
            self.assertFalse(ExternalIdentity.objects.exists())
            self.assertEqual(self.browser.get("/api/me").status_code, 401)
            self.assertTrue(IdentityAuditEvent.objects.filter(
                action="link", outcome="rejected", reason_code="sso_state_invalid",
            ).exists())
