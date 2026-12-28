"""Login lifecycle checks over real cookies, Django sessions and a loopback OAuth server."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.contrib.sessions.backends.base import UpdateError
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from jsonschema import Draft202012Validator

from .identity_contract import SsoRejected, VerifiedLogout
from .login_sessions import apply_verified_logout, revoke_provider_sessions
from .models import BrowserLoginSession, ExternalIdentity, IdentityAuditEvent, Workspace, WorkspaceMembership
from .oauth_adapter import OAuthAdapter
from .oauth_testing import oauth_configuration, oauth_server
from .persistent_sessions import SessionStore
from .sso_config import provider_for, validate_providers
from .test_sso import BrowserFlow


SESSIONS = "/api/account/login-sessions"
LOGIN = "/api/sso/test-oauth/login"
HINT = "X-Centaeris-Expired-Provider"


class LoginDeviceTests(BrowserFlow, TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from api.ninja_api import api
        cls.schema = api.get_openapi_schema()

    def check(self, response, path, code, method="post"):
        self.assertEqual(response.status_code, code, response.content)
        operation = self.schema["paths"][path][method]
        schemas = {str(k): v for k, v in operation["responses"].items()}
        body = schemas[str(code)]["content"]["application/json"]["schema"]
        Draft202012Validator({**body, "components": self.schema["components"]}).validate(response.json())
        return response.json()

    def test_device_scoping_and_wire_contract(self):
        other = Client(enforce_csrf_checks=True, HTTP_USER_AGENT="PrivateString Firefox/100 Linux")
        credentials = {"email": self.user.username, "password": self.password}
        self.assertFalse(self.check(self.post("/api/login", credentials, other), "/api/login", 200)["user"]["isExternalLogin"])
        stranger = Client(enforce_csrf_checks=True)
        self.check(stranger.get(SESSIONS), SESSIONS, 401, "get")
        self.check(stranger.get("/api/me"), "/api/me", 401, "get")
        errors = self.schema["paths"]["/api/me"]["get"]["responses"]
        self.assertIn(HINT, next(value for status, value in errors.items() if str(status) == "401")["headers"])
        stranger.force_login(get_user_model().objects.create_user(username="stranger"))
        body = self.check(self.browser.get(SESSIONS), SESSIONS, 200, "get")
        current, second = body["sessions"]
        self.assertTrue(current["isCurrent"])
        self.assertFalse(second["isCurrent"])
        self.assertIsNone(second["providerId"])
        self.assertIsNotNone(second["authenticatedAt"])
        other_row = BrowserLoginSession.objects.get(pk=other.session.session_key)
        self.assertEqual(second["expiresAt"], other_row.expire_date.isoformat())
        self.assertGreater(other_row.expire_date, timezone.now() + timedelta(days=29))
        self.assertIn("Firefox", second["deviceName"])
        for private in ("PrivateString", self.browser.session.session_key, other.session.session_key, self.user.email):
            self.assertNotIn(private, str(body))
        self.check(other.get(SESSIONS + "?userId=1"), SESSIONS, 400, "get")
        operation = SESSIONS + "/{sessionId}/revoke"
        path = operation.format(sessionId=second["id"])
        self.check(self.browser.post(path, {}, content_type="application/json"), operation, 403)
        self.check(self.post(path, {"session_id": second["id"]}), operation, 400)
        self.check(self.post(path, {}, stranger), operation, 404)
        stale = SessionStore(other.session.session_key)
        stale["inFlight"] = True
        self.assertEqual(self.check(self.post(path, {}), operation, 200), {"ok": True, "signedOut": False})
        self.check(self.post(path, {}), operation, 404)
        for method in (stale.save, stale.cycle_key):
            with self.assertRaises(UpdateError):
                method()
        self.assertEqual(other.get("/api/me").status_code, 401)
        self.assertEqual(stranger.get("/api/me").status_code, 200)
        self.assertEqual(self.browser.get("/api/me").status_code, 200)
        path = operation.format(sessionId=current["id"])
        self.assertTrue(self.check(self.post(path, {}), operation, 200)["signedOut"])
        self.assertEqual(self.browser.get("/api/me").status_code, 401)

    def test_revoke_all_requires_confirmation_and_admin_rechecks_privileges(self):
        all_sessions = SESSIONS + "/revoke-all"
        operation = "/api/admin/users/{userId}/login-sessions/revoke-all"
        path = operation.format(userId=self.user.pk)
        admin = Client(enforce_csrf_checks=True)
        admin.force_login(get_user_model().objects.create_superuser(username="admin"))
        other = Client()
        for payload in ({}, {"confirm": False}, {"confirm": 1}, {"confirm": True, "userId": "1"}):
            self.check(self.post(all_sessions, payload), all_sessions, 400)
        confirm = {"confirm": True}
        self.check(self.post(path, confirm), operation, 403)
        self.check(self.post(operation.format(userId=999999), confirm, admin), operation, 404)
        self.check(admin.post(path, confirm, content_type="application/json"), operation, 403)
        self.check(self.post(SESSIONS + "/logout-upstream", {}), SESSIONS + "/logout-upstream", 409)
        for actor, route, contract in [(admin, path, operation), (self.browser, all_sessions, all_sessions)]:
            self.browser.force_login(self.user)
            other.force_login(self.user)
            self.assertEqual(self.check(self.post(route, confirm, actor), contract, 200), {"ok": True})
            self.assertEqual(self.browser.get("/api/me").status_code, 401)
            self.assertEqual(other.get("/api/me").status_code, 401)
            self.assertEqual(admin.get("/api/me").status_code, 200)
        self.assertTrue(IdentityAuditEvent.objects.filter(action="admin_sessions_revoked", user_id=self.user.pk).exists())


@override_settings(WEB_ORIGIN="http://testserver", DEBUG=True, SSO_ALLOW_INSECURE_HTTP=True)
class FederatedSessionTests(BrowserFlow, TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.server = cls.enterClassContext(oauth_server())

    def setUp(self):
        super().setUp()
        self.config = oauth_configuration(self.server)
        self.enterContext(self.settings(SSO_PROVIDERS=[self.config]))
        self.source = provider_for("test-oauth").source
        self.identity = self.link(self.user, "alice")

    def link(self, user, name):
        return ExternalIdentity.objects.create(
            user=user, provider_id=self.source.provider_id, provider_name=self.source.display_name,
            subject="test-" + name, provider_fingerprint=self.source.fingerprint,
        )

    def external(self, **verified):
        browser = Client(enforce_csrf_checks=True)
        callback = self.approve(self.post(LOGIN, {}, browser))
        verify = OAuthAdapter.verify

        def adapt(adapter, request):
            return replace(verify(adapter, request), **verified)

        with patch.object(OAuthAdapter, "verify", adapt):
            result = browser.get(callback)
        self.assertEqual(result["Location"], "http://testserver/")
        self.assertTrue(browser.get("/api/me").json()["user"]["isExternalLogin"])
        return browser

    def test_fixed_expiry_supplies_only_provider_and_one_resume_bound_to_original_subject(self):
        browser = self.external()
        row = BrowserLoginSession.objects.get(pk=browser.session.session_key)
        self.assertEqual(row.expire_date, row.authenticated_at + timedelta(days=7))
        with patch("django.utils.timezone.now", return_value=row.expire_date - timedelta(seconds=1)):
            self.assertEqual(browser.get("/api/me").status_code, 200)
            self.assertEqual(browser.get(SESSIONS).json()["sessions"][0]["expiresAt"], row.expire_date.isoformat())
        with patch("django.utils.timezone.now", return_value=row.expire_date):
            sibling = Client(enforce_csrf_checks=True)
            sibling.cookies = deepcopy(browser.cookies)
            self.assertEqual(browser.get(SESSIONS).status_code, 401)
            expired = browser.get("/api/me", HTTP_ORIGIN="http://localhost:3000")
            self.assertIn(HINT, expired["Access-Control-Expose-Headers"])
            self.assertEqual(expired.status_code, 401)
            self.assertEqual(expired[HINT], "test-oauth")
            self.assertIn("no-store", expired["Cache-Control"])
            self.assertEqual(expired.json(), {"error": "authentication_required"})
            self.assertNotIn("sessionid", expired.cookies)
            self.assertNotIn(HINT, browser.get(SESSIONS))
            self.assertEqual(browser.post(LOGIN, {"resume": True}, content_type="application/json").status_code, 403)
            self.assertEqual(self.post(LOGIN, {"resume": True, "returnTo": "//example.test"}, browser).status_code, 400)
            started = self.post(LOGIN, {"resume": True, "returnTo": "/settings/security"}, browser)
            self.assertFalse(BrowserLoginSession.objects.filter(pk=row.pk).exists())
            self.assertEqual(self.post(LOGIN, {"resume": True}, sibling).status_code, 400)
            self.assertNotIn(HINT, sibling.get("/api/me"))
            self.assertEqual(browser.get(self.approve(started))["Location"], "http://testserver/settings/security")
            self.assertEqual(browser.get("/api/me").json()["user"]["id"], str(self.user.pk))

    def test_cleanup_retains_only_the_natural_expiry_resume_window(self):
        browser = self.external()
        row = BrowserLoginSession.objects.get(pk=browser.session.session_key)
        end = row.expire_date + timedelta(days=30)
        with patch("django.utils.timezone.now", return_value=end - timedelta(seconds=1)):
            call_command("clearsessions")
            expired = browser.get("/api/me")
            self.assertEqual(expired.status_code, 401)
            self.assertEqual(expired[HINT], "test-oauth")
            self.assertTrue(BrowserLoginSession.objects.filter(pk=row.pk).exists())
        with patch("django.utils.timezone.now", return_value=end):
            expired = browser.get("/api/me")
            self.assertEqual(expired.status_code, 401)
            self.assertNotIn(HINT, expired)
            self.assertEqual(self.post(LOGIN, {"resume": True}, browser).status_code, 400)
            call_command("clearsessions")
            self.assertFalse(BrowserLoginSession.objects.filter(pk=row.pk).exists())

    def test_password_login_replaces_external_settings_and_uses_local_idle_time(self):
        browser = self.external()
        old = browser.session.session_key
        credentials = {"email": self.user.username, "password": self.password}
        self.assertEqual(self.post("/api/login", credentials, browser).status_code, 200)
        row = BrowserLoginSession.objects.get(pk=browser.session.session_key)
        self.assertFalse(BrowserLoginSession.objects.filter(pk=old).exists())
        self.assertEqual(row.user_id, self.user.pk)
        self.assertEqual(row.external_identity_id, "")
        self.assertIsNone(row.absolute_expires_at)
        self.assertGreater(row.expire_date, timezone.now() + timedelta(days=29))

    def test_autologin_never_substitutes_another_account(self):
        self.link(get_user_model().objects.create_user(username="bob"), "bob")
        browser = self.external()
        with patch("django.utils.timezone.now", return_value=timezone.now() + timedelta(days=8)):
            callback = self.approve(self.post(LOGIN, {"resume": True}, browser), account="bob")
            self.assertIn("sso_state_invalid", browser.get(callback)["Location"])
            self.assertEqual(browser.get("/api/me").status_code, 401)
            self.assertNotIn(HINT, browser.get("/api/me"))

    def test_registered_logout_is_separate_and_does_not_trust_a_redirect_from_the_client(self):
        self.config["logoutUrl"] = "https://offline.example.test/end"
        browser = self.external()
        other = self.external()
        row = browser.get(SESSIONS).json()["sessions"][0]
        self.assertTrue(row["canLogoutUpstream"])
        self.assertEqual(row["providerName"], self.source.display_name)
        self.assertNotIn(self.config["logoutUrl"], str(row))
        path = SESSIONS + "/logout-upstream"
        self.assertEqual(self.post(path, {"logoutUrl": "https://evil.example.test"}, browser).status_code, 400)
        cookies = deepcopy(browser.cookies)
        self.assertEqual(self.post(path, {}, browser).json(), {"logoutUrl": self.config["logoutUrl"]})
        browser.cookies = cookies
        self.assertEqual(browser.get("/api/me").status_code, 401)
        self.assertNotIn(HINT, browser.get("/api/me"))
        self.assertEqual(other.get("/api/me").status_code, 200)
        self.assertEqual(self.post("/api/logout", {}, other).json(), {"ok": True})
        self.assertEqual(other.get("/api/me").status_code, 401)
        self.assertEqual(self.browser.get("/api/me").status_code, 200)
        for action in ("logout", "upstream_logout"):
            self.assertTrue(IdentityAuditEvent.objects.filter(action=action).exists())

    def test_config_and_verified_eligibility_bound_the_deadline(self):
        self.config["sessionLifetimeSeconds"] = 600
        first = self.external()
        record = BrowserLoginSession.objects.get(pk=first.session.session_key)
        self.assertEqual(record.expire_date, record.authenticated_at + timedelta(minutes=10))
        sooner = timezone.now() + timedelta(minutes=2)
        second = self.external(expires_at=sooner + timedelta(seconds=30), eligible_until=sooner)
        self.assertEqual(second.get(SESSIONS).json()["sessions"][0]["expiresAt"], sooner.isoformat())
        with self.settings(SSO_PROVIDERS=[]):
            self.assertEqual(second.get("/api/me").status_code, 401)
            self.assertEqual(first.get("/api/me").status_code, 401)
        with patch("django.utils.timezone.now", return_value=sooner + timedelta(days=1)):
            for browser in (first, second):
                self.assertNotIn(HINT, browser.get("/api/me"))
                self.assertEqual(self.post(LOGIN, {"resume": True}, browser).status_code, 400)
        self.assertEqual(self.browser.get("/api/me").status_code, 200)

    def test_invalid_configuration_does_not_expose_credentials_or_allow_http_logout(self):
        for invalid in ({"sessionLifetimeSeconds": False}, {"session_lifetime_seconds": 30},
                        {"sessionLifetimeSeconds": 0}, {"logoutUrl": "http://localhost/logout"},
                        {"logoutUrl": "https://user:secret@site.test/"}, {"logoutUrl": "https://site.test/?token=x"}):
            with self.assertRaisesRegex(RuntimeError, "^Invalid OAuth provider configuration$"):
                validate_providers([self.config | invalid], allow_insecure_http=True)

    def test_verified_notice_matches_subject_and_session_and_replay_cannot_revoke_a_new_login(self):
        first = self.external(upstream_session_id="private-upstream-id")
        other = self.external(upstream_session_id="other-private-id")
        notice = VerifiedLogout("test-oauth", "private-notification", "private-upstream-id", self.identity.subject)
        for invalid in (replace(notice, provider_id="other"), replace(notice, subject=None, upstream_session_id=None)):
            with self.assertRaises(SsoRejected):
                apply_verified_logout(self.source, invalid)
        self.assertEqual(apply_verified_logout(self.source, notice), 1)
        self.assertEqual(first.get("/api/me").status_code, 401)
        self.assertNotIn(HINT, first.get("/api/me"))
        new = self.external(upstream_session_id="private-upstream-id")
        self.assertEqual(apply_verified_logout(self.source, notice), 0)
        self.assertEqual(new.get("/api/me").status_code, 200)
        self.assertEqual(other.get("/api/me").status_code, 200)
        all_devices = replace(notice, notification_id="second-notice", upstream_session_id=None)
        self.assertEqual(apply_verified_logout(self.source, all_devices), 2)
        self.assertEqual(self.browser.get("/api/me").status_code, 200)
        audit = str(list(IdentityAuditEvent.objects.values()))
        for private in (notice.notification_id, notice.upstream_session_id, self.identity.subject):
            self.assertNotIn(private, audit + repr(notice))

    def test_provider_revocation_prevents_an_in_flight_save_from_restoring_either_device(self):
        browser = self.external()
        another = self.external()
        stale = browser.session
        stale["inFlight"] = True
        stale.save()

        self.assertEqual(revoke_provider_sessions("test-oauth", actor_id=self.user.pk), 2)
        for device in (browser, another):
            self.assertEqual(device.get("/api/me").status_code, 401)
        with self.assertRaises(UpdateError):
            stale.save()

    def test_shorter_limit_is_irreversible_and_administrative_expiry_cannot_auto_login(self):
        browser = self.external()
        row = BrowserLoginSession.objects.get(pk=browser.session.session_key)
        self.config["sessionLifetimeSeconds"] = 500
        self.assertEqual(browser.get("/api/me").status_code, 200)
        self.config["sessionLifetimeSeconds"] = 9999
        self.assertEqual(browser.get(SESSIONS).json()["sessions"][0]["expiresAt"],
                         (row.authenticated_at + timedelta(seconds=500)).isoformat())
        with patch("django.utils.timezone.now", return_value=row.authenticated_at + timedelta(seconds=100)):
            self.config["sessionLifetimeSeconds"] = 60
            cookies = deepcopy(browser.cookies)
            denied = browser.get("/api/me")
            self.assertEqual(denied.status_code, 401)
            self.assertNotIn(HINT, denied)
            browser.cookies = cookies
            self.config["sessionLifetimeSeconds"] = 9999
            self.assertEqual(browser.get("/api/me").status_code, 401)
            self.assertFalse(BrowserLoginSession.objects.filter(pk=row.pk).exists())

    def test_account_and_provider_revocation_cancel_pending_resume_attempts(self):
        for revoke in ("all", "account", "provider"):
            self.browser.force_login(self.user)
            browser = self.external()
            with patch("django.utils.timezone.now", return_value=timezone.now() + timedelta(days=8)):
                callback = self.approve(self.post(LOGIN, {"resume": True}, browser))
                if revoke == "all":
                    self.assertEqual(self.post(SESSIONS + "/revoke-all", {"confirm": True}).status_code, 200)
                elif revoke == "account":
                    self.user.is_active = False
                    self.user.save(update_fields=["is_active"])
                    self.user.is_active = True
                    self.user.save(update_fields=["is_active"])
                else:
                    revoke_provider_sessions("test-oauth", actor_id=self.user.pk)
                self.assertIn("sso_state_invalid", browser.get(callback)["Location"])
                self.assertEqual(browser.get("/api/me").status_code, 401)

    def test_disabled_provider_is_rechecked_inside_invitation_acceptance(self):
        owner = get_user_model().objects.create_user(username="inviter")
        workspace = Workspace.objects.create(name="Invitation", createdBy=owner)
        WorkspaceMembership.objects.create(workspace=workspace, user=owner, role="owner")
        inviter = Client(enforce_csrf_checks=True)
        inviter.force_login(owner)
        issued = self.post(f"/api/workspaces/{workspace.pk}/invitations",
                           {"email": self.user.email, "role": "member"}, inviter)
        token = parse_qs(urlsplit(issued.json()["inviteUrl"]).fragment)["token"][0]
        browser = self.external()
        with self.settings(SSO_PROVIDERS=[]):
            denied = self.post("/api/invitations/accept", {"token": token}, browser)
            self.assertEqual(denied.status_code, 401)
            self.assertEqual(denied.json(), {"error": "invitation_login_required"})
            self.assertFalse(WorkspaceMembership.objects.filter(workspace=workspace, user=self.user).exists())
        self.assertNotIn(HINT, browser.get("/api/me"))
        accepted = self.post("/api/invitations/accept", {"token": token})
        self.assertEqual(accepted.status_code, 200)

    def test_password_rotation_preserves_only_the_current_external_deadline(self):
        browser = self.external()
        row = BrowserLoginSession.objects.get(pk=browser.session.session_key)
        csrf = browser.get("/api/csrf").json()["csrfToken"]
        response = browser.patch("/api/account/password", {
            "currentPassword": self.password, "newPassword": "Changed-test-only-passphrase!2027",
        }, content_type="application/json", HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(browser.session.session_key, row.pk)
        self.assertTrue(browser.get("/api/me").json()["user"]["isExternalLogin"])
        current, = browser.get(SESSIONS).json()["sessions"]
        self.assertEqual(current["id"], str(row.login_id))
        self.assertEqual(current["expiresAt"], row.expire_date.isoformat())
        self.assertEqual(self.browser.get("/api/me").status_code, 401)

    def test_verified_sid_logout_cancels_only_the_corresponding_pending_resume(self):
        first = self.external(upstream_session_id="first-private-id")
        second = self.external(upstream_session_id="second-private-id")
        with patch("django.utils.timezone.now", return_value=timezone.now() + timedelta(days=8)):
            first_callback = self.approve(self.post(LOGIN, {"resume": True}, first))
            second_callback = self.approve(self.post(LOGIN, {"resume": True}, second))
            notice = VerifiedLogout("test-oauth", "logout-first", upstream_session_id="first-private-id")
            apply_verified_logout(self.source, notice)
            self.assertIn("sso_state_invalid", first.get(first_callback)["Location"])
            self.assertEqual(first.get("/api/me").status_code, 401)
            self.assertEqual(second.get(second_callback)["Location"], "http://testserver/")
            self.assertEqual(second.get("/api/me").status_code, 200)
            self.assertEqual(self.browser.get("/api/me").status_code, 200)

    def test_verified_subject_logout_during_exchange_cancels_consumed_resume(self):
        browser = self.external()
        verify = OAuthAdapter.verify

        def notify_before_callback(adapter, request):
            principal = verify(adapter, request)
            notice = VerifiedLogout("test-oauth", "logout-subject", subject=self.identity.subject)
            apply_verified_logout(self.source, notice)
            return principal

        with patch("django.utils.timezone.now", return_value=timezone.now() + timedelta(days=8)):
            callback = self.approve(self.post(LOGIN, {"resume": True}, browser))
            with patch.object(OAuthAdapter, "verify", notify_before_callback):
                self.assertIn("sso_state_invalid", browser.get(callback)["Location"])
            self.assertEqual(browser.get("/api/me").status_code, 401)
            self.assertNotIn(HINT, browser.get("/api/me"))
            self.assertEqual(self.browser.get("/api/me").status_code, 200)

    def test_unchanged_login_expiring_after_mutation_does_not_replace_the_committed_response(self):
        from .http import login_sessions

        browser = self.external()
        row = BrowserLoginSession.objects.get(pk=browser.session.session_key)
        target = browser.get(SESSIONS).json()["sessions"][1]["id"]
        audit = login_sessions.audit_login
        with patch("django.utils.timezone.now", return_value=row.expire_date - timedelta(seconds=1)) as clock:
            def finish_commit(*args):
                audit(*args)
                clock.return_value = row.expire_date + timedelta(seconds=1)

            with patch.object(login_sessions, "audit_login", finish_commit):
                result = self.post(f"{SESSIONS}/{target}/revoke", {}, browser)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json(), {"ok": True, "signedOut": False})
            self.assertNotIn("sessionid", result.cookies)
            self.assertEqual(self.browser.get("/api/me").status_code, 401)
            expired = browser.get("/api/me")
            self.assertEqual(expired.status_code, 401)
            self.assertEqual(expired[HINT], "test-oauth")
