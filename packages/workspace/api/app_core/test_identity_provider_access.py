"""Provider availability across administration, public discovery, and real callbacks."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from jsonschema import Draft202012Validator

from .identity import register_provider
from .models import ExternalIdentity, IdentityAuditEvent, IdentityProviderRegistration, Installation, SsoAuthorizationAttempt
from .oauth_adapter import OAuthAdapter
from .oauth_testing import oauth_configuration, oauth_server
from .sso_config import provider_for
from .test_sso import BrowserFlow


ADMIN = "/api/admin/identity-providers"
UPDATE = ADMIN + "/{providerId}"
PUBLIC = "/api/sso/providers"
LOGIN = "/api/sso/test-oauth/login"
LINK = "/api/account/external-identities/test-oauth/link"


@override_settings(WEB_ORIGIN="http://testserver", DEBUG=True, SSO_ALLOW_INSECURE_HTTP=True)
class IdentityProviderAccessTests(BrowserFlow, TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from api.ninja_api import api
        cls.schema = api.get_openapi_schema()
        cls.server = cls.enterClassContext(oauth_server())

    def setUp(self):
        super().setUp()
        self.config = oauth_configuration(self.server)
        self.enterContext(self.settings(SSO_PROVIDERS=[self.config]))
        self.admin = Client(enforce_csrf_checks=True)
        self.actor = get_user_model().objects.create_superuser(username="admin@example.test")
        self.admin.force_login(self.actor)

    def check(self, response, code, *, write=False):
        self.assertEqual(response.status_code, code, response.content)
        self.assertIn("no-store", response["Cache-Control"])
        path, method = (UPDATE, "patch") if write else (ADMIN, "get")
        responses = self.schema["paths"][path][method]["responses"]
        schema = next(body for key, body in responses.items() if str(key) == str(code))
        body = schema["content"]["application/json"]["schema"]
        Draft202012Validator({**body, "components": self.schema["components"]}).validate(response.json())
        for key in ("clientId", "clientSecret", "authorizeUrl", "tokenUrl", "userinfoUrl"):
            self.assertNotIn(self.config[key], str(response.json()))
        return response.json()

    def read(self, browser=None):
        return self.check((browser or self.admin).get(ADMIN), 200)["providers"][0]

    def update(self, revision, enabled, *, browser=None, code=200, path="test-oauth", **extra):
        client = browser or self.admin
        csrf = client.get("/api/csrf").json()["csrfToken"]
        response = client.patch(UPDATE.format(providerId=path), {"revision": revision, "enabled": enabled, **extra},
                                content_type="application/json", HTTP_X_CSRFTOKEN=csrf)
        return self.check(response, code, write=True)

    def external(self, user):
        source = provider_for("test-oauth").source
        ExternalIdentity.objects.create(user=user, provider_id=source.provider_id, subject="test-alice",
            provider_name=source.display_name, provider_fingerprint=source.fingerprint)
        client = Client(enforce_csrf_checks=True)
        callback = self.approve(self.post(LOGIN, {}, client))
        self.assertEqual(client.get(callback)["Location"], "http://testserver/")
        self.assertTrue(client.get("/api/me").json()["user"]["isExternalLogin"])
        return client

    @override_settings(INSTALL_MODE="web")
    def test_installation_errors_precede_authentication_and_csrf(self):
        anonymous = Client(enforce_csrf_checks=True)
        for state, status, reason in (("pending", 403, "installation_required"),
                                      ("blocked", 503, "installation_unavailable")):
            Installation.objects.update(status=state, admin_id=None, workspace_id="")
            for response, write in ((anonymous.get(ADMIN), False),
                                    (anonymous.patch(UPDATE.format(providerId="test-oauth")), True)):
                self.assertEqual(self.check(response, status, write=write), {"error": reason})

    def test_deployment_oauth_can_hide_its_button_without_disabling_direct_login(self):
        original = provider_for("test-oauth").source
        with self.settings(SSO_PROVIDERS=[{**self.config, "showLoginButton": True}]):
            self.assertEqual(provider_for("test-oauth").source.revision, original.revision)
            self.assertEqual(Client().get(PUBLIC).json()["providers"][0]["id"], "test-oauth")
        with self.settings(SSO_PROVIDERS=[{**self.config, "showLoginButton": False}]):
            hidden = provider_for("test-oauth").source
            self.assertEqual(hidden.fingerprint, original.fingerprint)
            self.assertNotEqual(hidden.revision, original.revision)
            self.assertEqual(Client().get(PUBLIC).json(), {"providers": []})
            self.assertTrue(self.read()["enabled"])
            self.external(self.user)

    def test_admin_and_public_contracts_are_separate(self):
        self.check(Client().get(ADMIN), 401)
        self.check(self.browser.get(ADMIN), 403)
        self.check(self.admin.get(ADMIN + "?includeSecrets=true"), 400)
        provider = self.read()
        public = {"id": "test-oauth", "displayName": "Test OAuth"}
        self.assertEqual(Client().get(PUBLIC).json(), {"providers": [public]})
        self.assertEqual(provider, {**public, "protocol": "oauth2", "enabled": True,
                                   "revision": provider["revision"], "isCurrentLogin": False})
        version = provider["revision"]
        path = UPDATE.format(providerId="test-oauth")
        payload = {"revision": version, "enabled": False}
        self.check(self.admin.patch(path, payload, content_type="application/json"), 403, write=True)
        self.check(Client().patch(path, payload, content_type="application/json"), 401, write=True)
        self.update(version, False, browser=self.browser, code=403)
        self.update(version, False, path="missing", code=404)
        self.update(version, False, path="test-oauth?enable=false", code=400)
        self.update(version, False, clientSecret=self.config["clientSecret"], code=400)
        self.update(version, 0, code=400)
        self.update(version, False, provider_id="other", code=400)
        self.update("", False, code=400)
        self.assertEqual(self.read(), provider)

    def test_disabled_registration_outlives_configuration_and_stale_edits(self):
        first = self.read()
        version = first["revision"]
        with self.settings(SSO_PROVIDERS=[{**self.config, "displayName": "New label"}]):
            self.assertEqual(self.update(version, False, code=409), {"error": "identity_provider_changed"})
        self.assertEqual(self.update(version, True), {"provider": first, "signedOut": False})
        result = self.update(version, False)
        disabled = result["provider"]
        self.assertFalse(disabled["enabled"])
        self.assertFalse(result["signedOut"])
        self.assertNotEqual(version, disabled["revision"])
        self.assertEqual(self.read(), disabled)
        with self.settings(SSO_PROVIDERS=[]):
            self.assertEqual(self.admin.get(ADMIN).json(), {"providers": []})
            self.update(disabled["revision"], True, code=404)
        register_provider(provider_for("test-oauth").source)
        self.assertFalse(self.read()["enabled"])
        self.update(version, True, code=409)
        new = self.update(disabled["revision"], True)["provider"]
        self.assertTrue(new["enabled"])
        self.assertNotEqual(version, new["revision"])
        self.update(version, False, code=409)
        self.assertEqual(self.read(), new)
        self.assertEqual(set(IdentityAuditEvent.objects.filter(actor_id=self.actor.pk).values_list("action", flat=True)),
                         {"provider_disabled", "provider_logout", "provider_enabled"})

    def test_disable_revokes_target_sessions_and_challenges_while_password_login_stays_active(self):
        signed_in = self.external(self.user)
        pending = Client(enforce_csrf_checks=True)
        callback = self.approve(self.post(LOGIN, {}, pending))
        disabled = self.update(self.read()["revision"], False)["provider"]
        self.assertFalse(SsoAuthorizationAttempt.objects.filter(expires_at__gt=timezone.now()).exists())
        self.assertEqual(signed_in.get("/api/me").status_code, 401)
        self.assertNotIn("X-Centaeris-Expired-Provider", signed_in.get("/api/me"))
        self.assertEqual(self.browser.get("/api/me").status_code, 200)
        self.assertEqual(Client().get(PUBLIC).json(), {"providers": []})
        self.assertFalse(self.browser.get("/api/account/external-identities").json()["providers"][0]["enabled"])
        self.assertEqual(self.post(LOGIN, {}, pending).status_code, 404)
        self.assertEqual(self.post(LINK, {"currentPassword": self.password}).status_code, 404)
        self.update(disabled["revision"], True)
        self.assertIn("ssoError=sso_state_invalid", pending.get(callback)["Location"])
        self.assertEqual(pending.get("/api/me").status_code, 401)
        self.assertEqual(signed_in.get("/api/me").status_code, 401)
        self.assertEqual(pending.get(self.approve(self.post(LOGIN, {}, pending)))["Location"], "http://testserver/")

    def test_demotion_after_authentication_prevents_writes_even_on_first_registration(self):
        from .http import identity_providers

        change = identity_providers.change_access

        def demote(request, source, payload):
            get_user_model().objects.filter(pk=request.user.pk).update(is_superuser=False)
            return change(request, source, payload)

        version = self.read()["revision"]
        with patch.object(identity_providers, "change_access", demote):
            self.assertEqual(self.update(version, False, code=403), {"error": "superuser_required"})
        self.assertFalse(IdentityProviderRegistration.objects.exists())
        self.assertFalse(IdentityAuditEvent.objects.filter(action="provider_disabled").exists())

    def test_admin_disabled_own_provider(self):
        current = self.external(self.actor)
        entry = self.read(current)
        self.assertTrue(entry["isCurrentLogin"])
        self.assertFalse(self.read()["isCurrentLogin"])
        result = self.update(entry["revision"], False, browser=current)
        self.assertTrue(result["signedOut"])
        self.assertFalse(result["provider"]["isCurrentLogin"])
        self.assertEqual(current.get("/api/me").status_code, 401)
        self.assertEqual(self.admin.get("/api/me").status_code, 200)

    def test_disable_and_reenable_during_exchange_cannot_complete_a_pending_link(self):
        callback = self.approve(self.post(LINK, {"currentPassword": self.password}))
        verify = OAuthAdapter.verify

        def toggle(adapter, request):
            principal = verify(adapter, request)
            disabled = self.update(self.read()["revision"], False)["provider"]
            self.update(disabled["revision"], True)
            return principal

        with patch.object(OAuthAdapter, "verify", toggle):
            self.assertIn("ssoError=sso_state_invalid", self.browser.get(callback)["Location"])
        self.assertFalse(ExternalIdentity.objects.exists())
        self.assertEqual(self.browser.get("/api/me").status_code, 200)

    def test_disabled_source_does_not_hide_other_sources_or_release_its_namespace(self):
        entry = self.update(self.read()["revision"], False)["provider"]
        independent = oauth_configuration(self.server, provider_id="secondary", displayName="Second")
        with self.settings(SSO_PROVIDERS=[self.config, independent]):
            self.assertEqual(Client().get(PUBLIC).json(), {"providers": [{"id": "secondary", "displayName": "Second"}]})
        with self.settings(SSO_PROVIDERS=[{**self.config, "clientId": "replaced-client"}]):
            self.assertEqual(Client().get(PUBLIC).json(), {"providers": []})
            self.assertEqual(self.admin.get(ADMIN).json(), {"providers": []})
            self.update(entry["revision"], True, code=409)
        self.assertFalse(IdentityProviderRegistration.objects.get().enabled)
