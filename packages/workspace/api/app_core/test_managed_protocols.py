"""Deployment references, browser-visible metadata and real TLS probes for managed sign-in."""

import json
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from django.test import Client, SimpleTestCase, TestCase, override_settings
from jsonschema import Draft202012Validator

from .identity_contract import SsoRejected
from .managed_oauth import parse_clients, parse_configuration
from .models import IdentityProviderConfiguration
from .sso_config import provider_for
from .test_managed_identity_providers import MANAGE, ORIGIN, PUBLIC, ManagedProviderFlow
from .test_oidc_adapter import OidcIssuer
from .test_saml_adapter import signing_pair


class ProtocolReferenceTests(SimpleTestCase):
    def test_clients_reject_ambiguous_trust_and_protocol_specific_fields(self):
        oidc = {"protocol": "oidc", "issuer": "https://id.example.test", "clientId": "client",
                "clientSecret": "private-value"}
        for invalid in (
            {**oidc, "trustedOrigins": ["https://example.test/profile"]},
            {**oidc, "issuer": "http://example.test"}, {**oidc, "protocol": "other"},
            {**oidc, "scope": "openid"}, {**oidc, "clientSecret": ""},
            {"protocol": "cas", "serverUrl": "http://127.0.0.1/cas"},
            {"protocol": "cas", "serverUrl": "https://id.example.test", "casVersion": "2.0"},
            {"protocol": "saml", "ssoUrl": "https://id.example.test/sso", "idpEntityId": "issuer",
             "idpCertificates": ["private-value"]},
        ):
            with self.assertRaises(RuntimeError) as exc:
                parse_clients(json.dumps({"test": invalid}))
            self.assertNotIn("private-value", str(exc.exception))

    @override_settings(WEB_ORIGIN=ORIGIN)
    def test_rotated_credentials_preserve_identity_but_retargeted_issuer_is_unusable(self):
        public = {"protocol": "oidc", "issuer": "https://id.example.test", "clientId": "client"}
        config = parse_configuration({**public, "clientSecretRef": "school", "displayName": "Campus",
                                      "workspaceIds": ["workspace"]})
        for secret in ("old-private", "new-private"):
            refs = parse_clients(json.dumps({"school": {**public, "clientSecret": secret}}))
            with self.settings(SSO_CLIENT_SECRETS=refs):
                provider = config.resolve("campus")
                self.assertEqual(provider.source, config.source("campus"))
                self.assertEqual(provider.client_secret.get_secret_value(), secret)
                self.assertNotIn(secret, repr(provider))
        refs = parse_clients(json.dumps({"school": {**public, "clientSecret": "rotated",
                                                    "issuer": "https://other.example.test"}}))
        with self.settings(SSO_CLIENT_SECRETS=refs), self.assertRaises(SsoRejected) as exc:
            config.resolve("campus")
        self.assertEqual(exc.exception.code, "identity_provider_endpoint_untrusted")


@override_settings(WEB_ORIGIN=ORIGIN)
class ManagedProtocolTests(ManagedProviderFlow, TestCase):
    def setUp(self):
        super().setUp()
        self.origin = f"https://127.0.0.1:{self.server.server_port}"
        self.server.status.update({"/cas/login": 200, "/cas/p3/serviceValidate": 400,
                                   "/cas/serviceValidate": 405, "/sso": 302})

    def configure(self, public, **private):
        refs = parse_clients(json.dumps({"school": {**public, **private}, "oauth": self.reference}))
        self.enterContext(self.settings(SSO_CLIENT_SECRETS=refs))
        self.assertEqual(self.read()["secretRefs"], [
            {"name": "school", "logoutUrl": None, **public}, {"name": "oauth", **self.endpoints},
        ])
        self.settings_body = {**public, "clientSecretRef": "school", "displayName": "Campus",
                              "workspaceIds": [self.workspace.pk], "targetWorkspaceId": self.workspace.pk,
                              "provisioningMode": "automatic", "allowedAttributes": ["groups"]}

    def exercise(self, protocol, query_field):
        self.assertEqual(self.edit("validate"), {"ok": True})
        self.assertEqual(self.edit("test-connection"), {"ok": True})
        saved = self.edit()["provider"]
        self.assertFalse(saved["enabled"])
        self.assertEqual(saved["protocol"], protocol)
        config, = self.read()["providers"]
        self.assertEqual({k: config["configuration"][k] for k in self.settings_body}, self.settings_body)
        self.assertEqual(self.edit(version=saved["revision"])["provider"], saved)
        self.assertEqual(provider_for("campus").source.owner, "database")
        target = urlsplit(self.trial(saved["revision"]).json()["authorizationUrl"])
        self.assertIn(query_field, parse_qs(target.query))
        self.assertEqual(Client().get(PUBLIC).json(), {"providers": []})
        self.toggle(saved["revision"], True)
        self.assertEqual(Client().get(PUBLIC).json(), {"providers": [{"id": "campus", "displayName": "Campus"}]})
        return target

    def test_oidc_discovery_and_keys_over_tls(self):
        op = OidcIssuer(self.origin)

        class Discovery(self.server.RequestHandlerClass):
            def do_GET(self):
                if self.path == "/.well-known/openid-configuration":
                    return self.respond(200, op.metadata)
                if self.path == "/keys":
                    return self.respond(200, op.jwks)
                return super().do_GET()

        self.enterContext(patch.object(self.server, "RequestHandlerClass", Discovery))
        self.configure({"protocol": "oidc", "issuer": op.issuer, "clientId": op.client_id},
                       clientSecret=self.server.client_secret, trustedOrigins=["https://profile.example.test"])
        self.edit(status=400, trustedOrigins=["https://untrusted.example.test"])
        self.edit(status=400, issuer="https://untrusted.example.test")
        self.edit(status=400, scope="profile")
        self.edit(status=400, scope="openid bad\x00scope")
        target = self.exercise("oidc", "nonce")
        self.assertEqual(parse_qs(target.query)["scope"], ["openid profile"])
        self.assertNotIn("trustedOrigins", self.read()["providers"][0]["configuration"])
        self.assertNotIn(self.server.client_secret, str(IdentityProviderConfiguration.objects.get().configuration))

    def test_saml_signed_request_keeps_keys_and_certificates_out_of_the_database(self):
        cert, key = signing_pair()
        self.configure({"protocol": "saml", "idpEntityId": "urn:campus:idp", "ssoUrl": self.origin + "/sso",
                        "sloUrl": None}, idpCertificates=[signing_pair()[0]], spCertificate=cert, spPrivateKey=key)
        self.edit(status=400, spPrivateKey=key)
        self.edit(status=400, idpCertificates=[cert])
        self.edit(status=400, ssoUrl="https://other.example.test/sso")
        target = self.exercise("saml", "SAMLRequest")
        self.assertIn("Signature", parse_qs(target.query))
        stored = IdentityProviderConfiguration.objects.get().configuration
        for conf in (self.read()["providers"][0]["configuration"], stored):
            self.assertFalse({"spPrivateKey", "spCertificate", "idpCertificates"}.intersection(conf))

    def test_cas_version_changes_invalidate_stale_edits_without_changing_namespace(self):
        self.configure({"protocol": "cas", "serverUrl": self.origin + "/cas/"})
        self.settings_body["casVersion"] = "3.0"
        self.edit(status=400, allowedAttributes=["org.groups"])
        self.edit(status=400, clientSecretRef="oauth")
        target = self.exercise("cas", "service")
        self.assertTrue(parse_qs(target.query)["service"][0].startswith(ORIGIN + "/api/sso/campus/callback?state="))
        before = provider_for("campus").source
        revision = self.read()["providers"][0]["revision"]
        self.edit(version=revision, casVersion="2.0")
        self.edit(status=409, version=revision)
        self.assertIn(("/cas/p3/serviceValidate", False), self.server.probes)
        self.assertIn(("/cas/serviceValidate", False), self.server.probes)
        after = provider_for("campus").source
        self.assertEqual(before.fingerprint, after.fingerprint)
        self.assertNotEqual(before.revision, after.revision)

    def test_schema_rejects_unknown_and_cross_protocol_fields_before_network_access(self):
        self.configure({"protocol": "cas", "serverUrl": self.origin + "/cas/"})
        self.settings_body["casVersion"] = "3.0"
        path = MANAGE + "/save"
        spec = self.schema["paths"][path]["post"]["requestBody"]["content"]["application/json"]["schema"]
        validator = Draft202012Validator({**spec, "components": self.schema["components"]})
        payload = {"id": "campus", "revision": None, "configuration": self.settings_body}
        validator.validate(payload)
        self.contract(self.post(path, payload, self.browser), "save", 403)
        self.contract(self.admin.post(path, payload, content_type="application/json"), "save", 403)
        for change in ({"protocol": "oidc"}, {"clientSecret": "secret"}, {"subjectField": "user"},
                       {"casVersion": "4.0"}, {"server_url": self.origin}, {"issuer": self.origin},
                       {"workspaceIds": ["bad\x00workspace"]}):
            self.assertFalse(validator.is_valid({**payload, "configuration": {**self.settings_body, **change}}))
            self.edit(status=400, **change)
        self.assertEqual(self.server.probes, [])
        self.assertFalse(IdentityProviderConfiguration.objects.exists())
