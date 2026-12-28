"""Loopback TLS and Django contracts for platform-managed OAuth sources."""

from contextlib import contextmanager
from datetime import timedelta
from ipaddress import ip_address
import json
import os
from pathlib import Path
import ssl
import tempfile
from unittest.mock import patch

import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from django.contrib.auth import get_user_model
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from jsonschema import Draft202012Validator

from .managed_oauth import parse_clients
from .migration_testing import isolated_migration_database
from .models import (
    ExternalIdentity, IdentityAuditEvent, IdentityProviderConfiguration, IdentityProviderRegistration,
    Installation, SsoAuthorizationAttempt, Workspace, WorkspaceMembership,
)
from .oauth_adapter import OAuthAdapter, probe_provider
from .oauth_testing import oauth_configuration, oauth_server
from .test_sso import BrowserFlow


ADMIN = "/api/admin/identity-providers"
MANAGE = ADMIN + "/manage"
TRIAL = "/settings/identity-providers"
ORIGIN = "https://testserver"
LOGIN = "/api/sso/campus/login"
LINK = "/api/account/external-identities/campus/link"
PUBLIC = "/api/sso/providers"


@contextmanager
def tls_provider():
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "OAuth loopback test")])
    now = timezone.now()
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), critical=False)
            .sign(key, hashes.SHA256()))
    with tempfile.TemporaryDirectory() as directory:
        ca = Path(directory) / "server.pem"
        private = Path(directory) / "key.pem"
        ca.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(ca, private)
        with oauth_server("campus", userinfo=lambda profile: {**profile, **server.claims},
                          tls_context=context) as server:
            server.claims = {}
            server.redirect_uri = ORIGIN + "/api/sso/campus/callback"

            class Handler(server.RequestHandlerClass):
                def do_HEAD(self):
                    server.probes.append((self.path, bool(self.headers.get("Authorization") or self.headers.get("Cookie"))))
                    self.send_response(server.status.get(self.path, 404))
                    self.send_header("Location", "/forbidden")
                    self.send_header("Set-Cookie", "probe=private")
                    self.end_headers()

                def redirect(self):
                    if self.path == "/forbidden":
                        server.followed = True
                    if self.path == server.redirect:
                        self.send_response(307)
                        self.send_header("Location", "/forbidden")
                        self.end_headers()
                        return True

                def do_GET(self):
                    if not self.redirect():
                        super().do_GET()

                def do_POST(self):
                    if not self.redirect():
                        super().do_POST()

            server.RequestHandlerClass = Handler
            with patch("requests.adapters.DEFAULT_CA_BUNDLE_PATH", str(ca)):
                yield server


class NamedClientTests(SimpleTestCase):
    def test_empty_and_invalid_deployment_configuration_is_redacted(self):
        self.assertEqual(parse_clients(""), {})
        self.assertEqual(parse_clients("{}"), {})
        data = {"clientId": "client", "clientSecret": "synthetic-private-value",
                "authorizeUrl": "https://id.example.test/auth", "tokenUrl": "https://id.example.test/token",
                "userinfoUrl": "https://id.example.test/me"}
        for changes in ({"clientSecret": ""}, {"unknown": True}, {"tokenUrl": "http://127.0.0.1/token"},
                        {"authorizeUrl": "https://id.example.test/?secret=private"},
                        {"userinfoUrl": "https://user:pass@id.example.test/me"},
                        {"logoutUrl": "https://id.example.test/exit#fragment"}):
            with self.assertRaisesRegex(RuntimeError, "^Invalid named OAuth client configuration$"):
                parse_clients(json.dumps({"campus": {**data, **changes}}))
        with self.assertRaises(RuntimeError):
            parse_clients('{"campus": {}, "campus": ' + json.dumps(data) + '}')
        self.assertNotIn(data["clientSecret"], str(parse_clients(json.dumps({"campus": data}))))


class ManagedProviderFlow(BrowserFlow):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from api.ninja_api import api
        cls.schema = api.get_openapi_schema()
        cls.server = cls.enterClassContext(tls_provider())

    def setUp(self):
        super().setUp()
        self.server.claims = {}
        self.server.probes = []
        self.server.status = {"/authorize": 302, "/token": 405, "/userinfo": 401}
        self.server.redirect = None
        self.server.followed = False
        self.admin = Client(enforce_csrf_checks=True)
        self.actor = get_user_model().objects.create_superuser(username="admin@example.test")
        self.admin.force_login(self.actor)
        origin = f"https://127.0.0.1:{self.server.server_port}"
        self.endpoints = {"clientId": self.server.client_id, "authorizeUrl": origin + "/authorize",
                          "tokenUrl": origin + "/token", "userinfoUrl": origin + "/userinfo", "logoutUrl": None}
        self.reference = {**self.endpoints, "clientSecret": self.server.client_secret}
        self.enterContext(self.settings(SSO_CLIENT_SECRETS=parse_clients(json.dumps({"school": self.reference}))))
        self.settings_body = {**self.endpoints, "displayName": "Campus", "subjectField": "sub",
                              "workspaceIds": [self.workspace.pk], "clientSecretRef": "school"}

    def contract(self, response, operation, status=200):
        self.assertEqual(response.status_code, status, response.content)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertNotIn(self.server.client_secret.encode(), response.content)
        method = "get" if operation in {"configuration", "applications"} else "post"
        responses = self.schema["paths"][MANAGE + "/" + operation][method]["responses"]
        spec = next(value for key, value in responses.items() if str(key) == str(status))
        schema = spec["content"]["application/json"]["schema"]
        Draft202012Validator({**schema, "components": self.schema["components"]}).validate(response.json())
        return response.json()

    def edit(self, action="save", *, version=None, status=200, **changes):
        body = {"id": "campus", "revision": version, "configuration": {**self.settings_body, **changes}}
        return self.contract(self.post(f"{MANAGE}/{action}", body, self.admin), action, status)

    def read(self):
        return self.contract(self.admin.get(MANAGE + "/configuration"), "configuration")

    def toggle(self, version, enabled):
        csrf = self.admin.get("/api/csrf").json()["csrfToken"]
        response = self.admin.patch(ADMIN + "/campus", {"revision": version, "enabled": enabled},
                                    content_type="application/json", HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()["provider"]["revision"]

    def trial(self, revision, status=200):
        response = self.post(MANAGE + "/test-login", {"id": "campus", "revision": revision}, self.admin)
        self.contract(response, "test-login", status)
        return response


@override_settings(WEB_ORIGIN=ORIGIN)
class ManagedProviderTests(ManagedProviderFlow, TestCase):
    def test_configuration_separates_admin_metadata_from_public_discovery(self):
        data = self.read()
        self.assertEqual(data["secretRefs"], [{"name": "school", **self.endpoints}])
        self.assertEqual(data["callbackBaseUrl"], ORIGIN + "/api/sso/")
        self.assertEqual(data["workspaces"], [{"id": self.workspace.pk, "name": self.workspace.name}])
        self.assertEqual(data["providers"], [])
        with self.settings(SSO_CLIENT_SECRETS={}, WEB_ORIGIN="http://localhost:3000"):
            self.assertEqual(self.read()["secretRefs"], [])
        self.assertEqual(self.edit("validate"), {"ok": True})
        self.assertEqual(self.server.probes, [])
        self.assertEqual(self.edit("test-connection"), {"ok": True})
        self.assertEqual(self.server.probes, [(path, False) for path in ("/authorize", "/token", "/userinfo")])
        self.assertFalse(IdentityProviderRegistration.objects.exists())
        saved = self.edit()["provider"]
        self.assertFalse(saved["enabled"])
        self.assertEqual(Client().get(PUBLIC).json(), {"providers": []})
        entry, = self.read()["providers"]
        self.assertEqual((entry["id"], entry["owner"], entry["revision"]), ("campus", "database", saved["revision"]))
        self.assertTrue(entry["configuration"]["showLoginButton"])
        self.assertEqual(entry["configuration"]["allowedAttributes"], [])
        self.assertNotIn(self.server.client_secret, str(IdentityProviderConfiguration.objects.get().configuration))
        self.assertEqual(self.post(LOGIN, {}, Client(enforce_csrf_checks=True)).status_code, 404)
        self.toggle(saved["revision"], True)
        self.assertEqual(Client().get(PUBLIC).json(), {"providers": [{"id": "campus", "displayName": "Campus"}]})

    def test_attribute_paths_match_the_request_schema_and_reject_invalid_input_before_probing(self):
        body = self.schema["paths"][MANAGE + "/save"]["post"]["requestBody"]
        spec = body["content"]["application/json"]["schema"]
        request = Draft202012Validator({**spec, "components": self.schema["components"]})
        payload = {"id": "campus", "revision": None, "configuration": self.settings_body}
        request.validate(payload)
        request.validate({**payload, "configuration": {**self.settings_body, "allowedAttributes": ["org.kind"]}})
        for changes in (
            {"allowed_attributes": ["org.kind"]}, {"allowedAttributes": None}, {"allowedAttributes": [1]},
            {"allowedAttributes": ["org.*"]}, {"allowedAttributes": ["org", "org"]},
            {"allowedAttributes": ["a" * 129]}, {"allowedAttributes": [f"x{i}" for i in range(33)]},
        ):
            with self.subTest(changes=changes):
                self.assertFalse(request.is_valid({**payload, "configuration": {**self.settings_body, **changes}}))
                self.assertEqual(self.edit(status=400, **changes), {"error": "identity_provider_request_invalid"})
        self.assertEqual(self.server.probes, [])
        self.assertFalse(IdentityProviderConfiguration.objects.exists())

    def test_attribute_revision_invalidates_old_attempts_and_filters_verified_profile(self):
        previous = self.edit()["provider"]["revision"]
        self.assertEqual(self.edit(version=previous, allowedAttributes=[])["provider"]["revision"], previous)
        pending = self.approve(self.trial(previous))
        paths = ["org.kind", "groups", "bad"]
        current = self.edit(version=previous, allowedAttributes=paths)["provider"]["revision"]
        self.assertNotEqual(previous, current)
        self.assertIn("ssoError=", self.admin.get(pending)["Location"])
        self.assertEqual(self.read()["providers"][0]["configuration"]["allowedAttributes"], paths)
        self.server.claims = {"org": {"kind": "private-kind", "other": "private-other"},
                              "groups": [7, 8], "bad": [7, "private-bad"], "admin": True}
        callback = self.approve(self.trial(current))
        verify = OAuthAdapter.verify
        principals = []

        def observe(adapter, request):
            principal = verify(adapter, request)
            principals.append(principal)
            return principal

        with patch.object(OAuthAdapter, "verify", observe):
            result = self.admin.get(callback)
        self.assertEqual(result["Location"], ORIGIN + TRIAL + "?ssoNotice=verified")
        principal, = principals
        self.assertEqual(dict(principal.attributes), {"org.kind": "private-kind", "groups": (7, 8)})
        self.assertEqual(principal.invalid_attributes, {"bad"})
        events = str(list(IdentityAuditEvent.objects.values()))
        recorded = events + str(self.read()) + str(dict(self.admin.session))
        for private in ("private-kind", "private-other", "private-bad"):
            self.assertNotIn(private, recorded)
        self.toggle(current, True)
        self.assertEqual(Client().get(PUBLIC).json(), {"providers": [{"id": "campus", "displayName": "Campus"}]})

    def test_admin_auth_csrf_unknown_fields_and_installation_gate(self):
        for action in ("validate", "test-connection", "save", "test-login"):
            url = MANAGE + "/" + action
            self.contract(Client().post(url, {}, content_type="application/json"), action, 401)
            self.contract(self.post(url, {}, self.browser), action, 403)
            self.contract(self.admin.post(url, {}, content_type="application/json"), action, 403)
            result = self.contract(self.post(url, {"clientSecret": self.server.client_secret}, self.admin), action, 400)
            self.assertEqual(result, {"error": "identity_provider_request_invalid"})
        self.contract(Client().get(MANAGE + "/configuration"), "configuration", 401)
        self.contract(self.browser.get(MANAGE + "/configuration"), "configuration", 403)
        self.contract(self.admin.get(MANAGE + "/configuration?raw=true"), "configuration", 400)
        self.edit(status=400, show_login_button=True)
        self.edit(status=400, showLoginButton=1)
        self.edit(status=400, clientSecret=self.server.client_secret)
        with self.settings(INSTALL_MODE="web"):
            Installation.objects.update(status="pending", admin_id=None, workspace_id="")
            self.contract(self.admin.get(MANAGE + "/configuration"), "configuration", 403)
            self.contract(self.admin.post(MANAGE + "/save", {}, content_type="application/json"), "save", 403)
        self.assertEqual(self.server.probes, [])
        self.assertFalse(IdentityProviderConfiguration.objects.exists())

    def test_failed_validation_connection_and_namespace_change_preserve_active_revision(self):
        version = self.toggle(self.edit()["provider"]["revision"], True)
        original = self.read()
        self.server.probes.clear()
        for changes, code in (
            ({"scope": "openid profile"}, "configuration_invalid"),
            ({"subjectField": "nested..id"}, "configuration_invalid"),
            ({"workspaceIds": []}, "request_invalid"),
            ({"workspaceIds": ["absent"]}, "workspace_invalid"),
            ({"workspaceIds": [self.workspace.pk, self.workspace.pk]}, "workspace_invalid"),
            ({"clientSecretRef": "PATH"}, "secret_unavailable"),
            ({"tokenUrl": self.endpoints["tokenUrl"] + "/other"}, "endpoint_untrusted"),
            ({"clientId": "another-client"}, "endpoint_untrusted"),
        ):
            self.assertEqual(self.edit(version=version, status=400, **changes)["error"], "identity_provider_" + code)
        self.assertEqual(self.edit(version=version, status=409, subjectField="other")["error"],
                         "identity_provider_namespace_conflict")
        self.assertEqual(self.server.probes, [])
        for endpoint, status in (("/token", 302), ("/userinfo", 302), ("/authorize", 500)):
            with patch.dict(self.server.status, {endpoint: status}):
                self.assertEqual(self.edit(version=version, status=502, displayName="Wrong")["error"],
                                 "identity_provider_connection_failed")
        self.assertNotIn(("/forbidden", False), self.server.probes)
        with patch("requests.adapters.DEFAULT_CA_BUNDLE_PATH", requests.certs.where()):
            self.edit("test-connection", version=version, status=502)
        with patch("requests.adapters.DEFAULT_CA_BUNDLE_PATH", "/missing-test-ca.pem"):
            self.edit("test-connection", version=version, status=502)
        self.assertEqual(self.read(), original)
        self.assertEqual(IdentityProviderConfiguration.objects.count(), 1)
        self.assertEqual(Client().get(PUBLIC).json()["providers"][0]["displayName"], "Campus")

    def test_save_rechecks_actor_and_revision_after_network_io(self):
        version = self.edit()["provider"]["revision"]

        def race(provider):
            probe_provider(provider)
            self.toggle(version, True)

        with patch("app_core.http.identity_providers.probe_provider", side_effect=race):
            self.assertEqual(self.edit(version=version, status=409, displayName="Lost update")["error"],
                             "identity_provider_changed")
        current = self.read()["providers"][0]
        self.assertEqual(current["configuration"]["displayName"], "Campus")

        def demote(provider):
            probe_provider(provider)
            get_user_model().objects.filter(pk=self.actor.pk).update(is_superuser=False)

        with patch("app_core.http.identity_providers.probe_provider", side_effect=demote):
            self.edit(version=current["revision"], status=403, displayName="Rejected")
        self.assertEqual(IdentityProviderConfiguration.objects.count(), 1)

    def test_saved_revision_trial_uses_real_pkce_without_login_or_link(self):
        version = self.edit()["provider"]["revision"]
        self.trial("a" * 64, status=409)
        original = self.admin.session.session_key
        callback = self.approve(self.trial(version))
        result = self.admin.get(callback)
        self.assertEqual(result["Location"], ORIGIN + TRIAL + "?ssoNotice=verified")
        self.assertIn("sso_state_invalid", self.admin.get(callback)["Location"])
        self.assertEqual(self.admin.session.session_key, original)
        self.assertEqual(self.admin.get("/api/me").json()["user"]["id"], str(self.actor.pk))
        self.assertFalse(self.admin.get("/api/me").json()["user"]["isExternalLogin"])
        cancelled = self.approve(self.trial(version), cancel=True)
        self.assertEqual(self.admin.get(cancelled)["Location"], ORIGIN + TRIAL + "?ssoError=sso_cancelled")
        self.assertFalse(ExternalIdentity.objects.exists())
        self.assertEqual(WorkspaceMembership.objects.count(), 1)
        self.assertEqual(get_user_model().objects.count(), 2)
        self.assertFalse(IdentityProviderRegistration.objects.get().enabled)
        events = str(list(IdentityAuditEvent.objects.values()))
        for private in ("test-alice", "Test Alice", self.server.client_secret, self.endpoints["tokenUrl"]):
            self.assertNotIn(private, events)

    def test_trial_rechecks_saved_version_and_superuser_before_and_after_exchange(self):
        version = self.edit()["provider"]["revision"]
        pending = self.approve(self.trial(version))
        version = self.edit(version=version, displayName="Updated")["provider"]["revision"]
        self.assertIn("ssoError=", self.admin.get(pending)["Location"])
        self.assertFalse(IdentityAuditEvent.objects.filter(action="test", outcome="success").exists())
        pending = self.approve(self.trial(version))
        verify = OAuthAdapter.verify

        def demote(adapter, request):
            principal = verify(adapter, request)
            get_user_model().objects.filter(pk=self.actor.pk).update(is_superuser=False)
            return principal

        with patch.object(OAuthAdapter, "verify", demote):
            self.assertIn("ssoError=superuser_required", self.admin.get(pending)["Location"])
        self.assertFalse(ExternalIdentity.objects.exists())
        self.assertFalse(IdentityAuditEvent.objects.filter(action="test", outcome="success").exists())

    def test_redirects_from_token_and_userinfo_cannot_forward_credentials(self):
        version = self.edit()["provider"]["revision"]
        for endpoint in ("/token", "/userinfo"):
            self.server.redirect = endpoint
            callback = self.approve(self.trial(version))
            self.assertIn("ssoError=sso_authorization_failed", self.admin.get(callback)["Location"])
            self.assertFalse(self.server.followed)
        self.assertFalse(ExternalIdentity.objects.exists())

    def test_hidden_button_dedicated_link_and_existing_workspace_membership(self):
        version = self.toggle(self.edit(showLoginButton=False)["provider"]["revision"], True)
        self.assertEqual(Client().get(PUBLIC).json(), {"providers": []})
        callback = self.approve(self.post(LINK, {"currentPassword": self.password}))
        self.assertIn("ssoNotice=linked", self.browser.get(callback)["Location"])
        anonymous = Client(enforce_csrf_checks=True)
        callback = self.approve(self.post(LOGIN, {"returnTo": "/workspaces?view=mine"}, anonymous))
        self.assertEqual(anonymous.get(callback)["Location"], ORIGIN + "/workspaces?view=mine")
        self.assertEqual(anonymous.get("/api/me").json()["user"]["id"], str(self.user.pk))
        other = Workspace.objects.create(name="Other", createdBy=self.actor)
        candidate = Client(enforce_csrf_checks=True)
        prior = self.approve(self.post(LOGIN, {}, candidate))
        version = self.edit(version=version, workspaceIds=[other.pk])["provider"]["revision"]
        self.assertIn("ssoError=", candidate.get(prior)["Location"])
        refused = self.approve(self.post(LOGIN, {}, candidate))
        self.assertEqual(candidate.get(refused)["Location"], ORIGIN + "/login?ssoError=sso_workspace_not_allowed")
        self.assertFalse(WorkspaceMembership.objects.filter(workspace=other, user=self.user).exists())
        self.assertEqual(WorkspaceMembership.objects.get().role, "owner")
        self.assertEqual(IdentityProviderConfiguration.objects.count(), 2)
        self.assertEqual(IdentityProviderConfiguration.objects.filter(active=True).count(), 1)
        self.edit(version=version, showLoginButton=False)
        self.assertEqual(IdentityProviderConfiguration.objects.count(), 2)
        self.assertEqual(IdentityProviderConfiguration.objects.filter(active=True).count(), 1)

    def test_disabling_then_reenabling_blocks_both_in_flight_callbacks(self):
        version = self.toggle(self.edit()["provider"]["revision"], True)
        guest = Client(enforce_csrf_checks=True)
        anonymous = self.approve(self.post(LOGIN, {}, guest))
        link = self.approve(self.post(LINK, {"currentPassword": self.password}))
        version = self.toggle(version, False)
        self.toggle(version, True)
        self.assertIn("ssoError=sso_state_invalid", self.browser.get(link)["Location"])
        self.assertIn("ssoError=sso_state_invalid", guest.get(anonymous)["Location"])
        self.assertFalse(ExternalIdentity.objects.exists())
        self.assertEqual(guest.get("/api/me").status_code, 401)
        self.assertEqual(self.browser.get("/api/me").status_code, 200)

    def test_removed_reference_fails_closed_and_still_allows_disable_and_repair(self):
        revision = self.toggle(self.edit()["provider"]["revision"], True)
        with self.settings(SSO_CLIENT_SECRETS={}):
            saved, = self.read()["providers"]
            self.assertEqual(saved["configuration"]["clientSecretRef"], "school")
            self.assertEqual(self.admin.get(ADMIN).json()["providers"][0]["revision"], revision)
            self.assertEqual(Client().get(PUBLIC).json(), {"providers": []})
            self.assertEqual(self.post(LOGIN, {}, Client(enforce_csrf_checks=True)).status_code, 404)
            self.trial(revision, status=404)
            disabled = self.toggle(revision, False)
            csrf = self.admin.get("/api/csrf").json()["csrfToken"]
            result = self.admin.patch(ADMIN + "/campus", {"revision": disabled, "enabled": True},
                                      content_type="application/json", HTTP_X_CSRFTOKEN=csrf)
            self.assertEqual(result.status_code, 400)
            self.assertEqual(result.json()["error"], "identity_provider_secret_unavailable")
            self.assertFalse(IdentityProviderRegistration.objects.get().enabled)
        with self.settings(SSO_CLIENT_SECRETS=parse_clients(json.dumps({"replacement": self.reference}))):
            repaired = self.edit(version=disabled, clientSecretRef="replacement")["provider"]
            self.assertFalse(repaired["enabled"])
            self.toggle(repaired["revision"], True)
            self.assertEqual(Client().get(PUBLIC).json()["providers"][0]["id"], "campus")

    def test_management_operations_do_not_mask_legal_provider_ids(self):
        ids = ["configuration", "save", "validate", "test-connection", "test-login", "manage"]
        deployed = [oauth_configuration(self.server, provider_id=name, **self.endpoints) for name in ids]
        with self.settings(SSO_PROVIDERS=deployed):
            entries = self.read()["providers"]
            self.assertEqual([item["id"] for item in entries], ids)
            for entry in entries:
                csrf = self.admin.get("/api/csrf").json()["csrfToken"]
                result = self.admin.patch(ADMIN + "/" + entry["id"],
                                          {"revision": entry["revision"], "enabled": False},
                                          content_type="application/json", HTTP_X_CSRFTOKEN=csrf)
                self.assertEqual(result.status_code, 200)
                self.assertFalse(result.json()["provider"]["enabled"])
            self.assertEqual(Client().get(PUBLIC).json(), {"providers": []})

    def test_trial_cannot_run_after_the_administrator_loses_access(self):
        version = self.edit()["provider"]["revision"]
        pending = self.approve(self.trial(version))
        get_user_model().objects.filter(pk=self.actor.pk).update(is_superuser=False)
        with patch.object(OAuthAdapter, "verify") as verify:
            result = self.admin.get(pending)
            self.assertEqual(result["Location"], ORIGIN + TRIAL + "?ssoError=superuser_required")
            verify.assert_not_called()
        self.assertFalse(ExternalIdentity.objects.exists())

    def test_cancelled_dedicated_login_cannot_redirect_to_its_start_route(self):
        self.toggle(self.edit(showLoginButton=False)["provider"]["revision"], True)
        guest = Client(enforce_csrf_checks=True)
        pending = self.approve(self.post(LOGIN, {"returnTo": "/login/campus"}, guest), cancel=True)
        self.assertEqual(guest.get(pending)["Location"], ORIGIN + "/login?ssoError=sso_cancelled")
        self.assertFalse(ExternalIdentity.objects.exists())

    def test_managed_probes_and_exchange_ignore_ambient_ca_and_proxy_credentials(self):
        with patch.dict(os.environ, {"REQUESTS_CA_BUNDLE": "/missing-test-ca.pem"}):
            version = self.edit()["provider"]["revision"]
            request = self.trial(version)
        callback = self.approve(request)
        with patch.dict(os.environ, {"REQUESTS_CA_BUNDLE": "/missing-test-ca.pem"}):
            self.assertIn("ssoNotice=verified", self.admin.get(callback)["Location"])

    def test_deployment_source_keeps_private_ca_support(self):
        deployed = oauth_configuration(self.server, provider_id="campus", **self.endpoints)
        bundle = requests.adapters.DEFAULT_CA_BUNDLE_PATH
        with self.settings(SSO_PROVIDERS=[deployed]):
            revision = self.read()["providers"][0]["revision"]
            callback = self.approve(self.trial(revision))
            with patch("requests.adapters.DEFAULT_CA_BUNDLE_PATH", requests.certs.where()), \
                    patch.dict(os.environ, {"REQUESTS_CA_BUNDLE": bundle}):
                self.assertIn("ssoNotice=verified", self.admin.get(callback)["Location"])

    def test_toggle_during_a_verified_login_cannot_issue_a_session(self):
        version = self.toggle(self.edit()["provider"]["revision"], True)
        self.browser.get(self.approve(self.post(LINK, {"currentPassword": self.password})))
        self.assertTrue(ExternalIdentity.objects.filter(provider_id="campus", user=self.user).exists())
        guest = Client(enforce_csrf_checks=True)
        pending = self.approve(self.post(LOGIN, {}, guest))
        verify = OAuthAdapter.verify

        def toggle(adapter, request):
            principal = verify(adapter, request)
            disabled = self.toggle(version, False)
            self.toggle(disabled, True)
            return principal

        with patch.object(OAuthAdapter, "verify", toggle):
            self.assertIn("ssoError=sso_state_invalid", guest.get(pending)["Location"])
        self.assertEqual(guest.get("/api/me").status_code, 401)
        self.assertEqual(self.browser.get("/api/me").status_code, 200)

    def test_deployment_read_only_and_saved_trial(self):
        deployed = oauth_configuration(self.server, provider_id="campus", **self.endpoints)
        with self.settings(SSO_PROVIDERS=[deployed]):
            entry, = self.read()["providers"]
            self.assertIsNone(entry["configuration"])
            self.assertEqual(entry["owner"], "deployment")
            self.assertEqual(self.edit(version=entry["revision"], status=409)["error"], "identity_provider_read_only")
            callback = self.approve(self.trial(entry["revision"]))
            self.assertIn("ssoNotice=verified", self.admin.get(callback)["Location"])
            self.assertFalse(IdentityProviderConfiguration.objects.exists())


class ManagedProviderMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_forward_retains_disabled_namespace_and_previous_attempts(self):
        previous = [("app_core", "0092_identity_provider_access")]
        target = [("app_core", "0093_managed_identity_providers")]
        with isolated_migration_database(previous) as db:
            old = MigrationExecutor(db).loader.project_state(previous).apps
            prior = old.get_model("app_core", "IdentityProviderRegistration").objects.create(
                provider_id="example", protocol="oauth2", owner="deployment", fingerprint="a" * 64,
                enabled=False, access_revision=4)
            old.get_model("app_core", "SsoAuthorizationAttempt").objects.create(
                state_digest="a" * 64, session_digest="b" * 64, provider_id=prior.pk, purpose="login",
                provider_fingerprint=prior.fingerprint, return_to="/", expires_at=timezone.now())
            MigrationExecutor(db).migrate(target)
            MigrationExecutor(db).migrate(target)
            apps = MigrationExecutor(db).loader.project_state(target).apps
            registration = apps.get_model("app_core", "IdentityProviderRegistration").objects.get()
            self.assertEqual((registration.pk, registration.enabled, registration.access_revision), ("example", False, 4))
            attempts = apps.get_model("app_core", "SsoAuthorizationAttempt").objects
            self.assertEqual(attempts.get().purpose, "login")
            attempts.create(state_digest="b" * 64, session_digest="c" * 64, provider_id=prior.pk,
                            purpose="test", provider_fingerprint=prior.fingerprint, return_to=TRIAL,
                            expires_at=timezone.now())
            with self.assertRaisesRegex(RuntimeError, "Cannot discard managed identity provider"):
                MigrationExecutor(db).migrate(previous)
