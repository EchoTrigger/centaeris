"""Exercise the public HTTP callbacks through real protocol adapters and account admission."""
from datetime import datetime, timedelta
import json
from unittest.mock import patch
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit

import requests
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from jsonschema import Draft202012Validator
from onelogin.saml2.utils import OneLogin_Saml2_Utils as Utils
from onelogin.saml2.xml_utils import OneLogin_Saml2_XML as XML

from .identity_contract import SsoRejected
from .identity import register_provider
from .login_sessions import revoke_provider_sessions
from .models import (
    ExternalIdentity, IdentityApplication, IdentityGroup, IdentityGroupRule, IdentityGroupVerification,
    SamlExchange, Source, SourceAudience, SourceGrant, SsoAuthorizationAttempt, WorkspaceGroup, WorkspaceMembership,
)
from .oauth_adapter import probe_provider
from .saml_adapter import SamlAdapter
from .sso_config import provider_for
from .test_cas_adapter import cas_server
from .test_oidc_adapter import OidcIssuer
from .test_saml_adapter import BASE, ISSUER, NS, ORIGIN, instant, signed_logout, signed_response, signing_pair
from .test_sso import BrowserFlow


PATH = "/api/sso/campus"
CALLBACK = PATH + "/callback"
LOGOUT = PATH + "/logout"


def form(path, fields, **headers):
    # The IdP's POST does not carry the original browser's SameSite=Lax cookies.
    return Client(enforce_csrf_checks=True).post(
        path, urlencode(fields, doseq=True), content_type="application/x-www-form-urlencoded", HTTP_ORIGIN=ISSUER, **headers,
    )


@override_settings(WEB_ORIGIN=ORIGIN)
class FederatedFlows(BrowserFlow, TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from api.ninja_api import api

        cls.schema = api.get_openapi_schema()

    def contract(self, response, method, action, status):
        self.assertEqual(response.status_code, status)
        operation = self.schema["paths"]["/api/sso/{provider_id}/" + action][method]
        definitions = {str(code): value for code, value in operation["responses"].items()}
        spec = definitions[str(status)]
        if status >= 400:
            body = spec["content"]["application/json"]["schema"]
            Draft202012Validator({**body, "components": self.schema["components"]}).validate(response.json())
        elif status in (302, 303):
            self.assertIn("Location", spec["headers"])
        elif action == "metadata":
            self.assertIn(response["Content-Type"].split(";")[0], spec["content"])
        elif action == "logout":
            self.assertEqual(response.content, b"")
            self.assertNotIn("content", spec)
        if method == "post":
            self.assertIn("application/x-www-form-urlencoded", operation["requestBody"]["content"])

    def setUp(self):
        super().setUp()
        self.guest = Client(enforce_csrf_checks=True)

    def configure(self, protocol, **options):
        config = {"providerId": "campus", "displayName": "Campus", "protocol": protocol, **options}
        if protocol != "oauth2":
            config.update(provisioningMode="automatic", targetWorkspaceId=self.workspace.pk,
                          workspaceIds=[self.workspace.pk])
        self.enterContext(self.settings(SSO_PROVIDERS=[config]))
        if protocol != "oauth2":
            register_provider(provider_for("campus").source)
            attribute, = config["allowedAttributes"]
            self.restricted_source("staff", attribute, "教师" if protocol == "cas" else "faculty")
            self.restricted_source("students", attribute, "student")

    def restricted_source(self, name, attribute, value):
        common = {"workspace": self.workspace, "createdBy": self.user, "name": name}
        group = WorkspaceGroup.objects.create(**common, kind="custom")
        target = IdentityGroup.objects.create(group=group, exclusive_set="category")
        IdentityGroupRule.objects.create(
            target=target, provider_id="campus", conditions={"match": "all", "conditions": [
                {"attribute": attribute, "operator": "contains", "values": [value]},
            ]},
        )
        source = Source.objects.create(**common, sourceType="fileTree", status="ready")
        SourceGrant.objects.create(workspace=self.workspace, source=source, workspaceGroup=group,
                                   accessLevel="read", createdBy=self.user)
        SourceAudience.objects.create(group=target, source=source)

    def begin(self):
        result = self.post(PATH + "/login", {"returnTo": "/workspaces"}, self.guest)
        self.assertEqual(result.status_code, 200, result.content)
        return dict(parse_qsl(urlsplit(result.json()["authorizationUrl"]).query))

    def admitted(self, result, subject, display):
        self.contract(result, "get", "callback", 302)
        self.assertEqual(result["Location"], ORIGIN + "/workspaces")
        identity = ExternalIdentity.objects.get(provider_id="campus", subject=subject)
        self.assertEqual(identity.display_name, display)
        member = WorkspaceMembership.objects.get(user_id=identity.user_id)
        self.assertEqual((member.workspace_id, member.role), (self.workspace.pk, "member"))
        me = self.guest.get("/api/me").json()["user"]
        self.assertTrue(me["isExternalLogin"])
        self.assertEqual(me["id"], str(identity.user_id))
        visible = self.guest.get(f"/api/workspaces/{self.workspace.pk}/sources")
        self.assertEqual(visible.status_code, 200)
        self.assertEqual([source["name"] for source in visible.json()["sources"]], ["staff"])

    def assert_signed_out(self):
        self.assertEqual(self.guest.get("/api/me").status_code, 401)
        self.assertEqual(self.browser.get("/api/me").status_code, 200)

    def cas_login(self, version):
        server = self.enterContext(cas_server())
        self.enterContext(self.settings(DEBUG=True, SSO_ALLOW_INSECURE_HTTP=True))
        self.configure("cas", casVersion=version, serverUrl=server.server_url, displayNameField="displayName",
                       allowedAttributes=["groups"])
        self.contract(Client().get(PATH + "/metadata"), "get", "metadata", 404)
        service = self.begin()["service"]
        self.assertTrue(service.startswith(BASE + "/callback?state="))
        ticket = server.issue(service)
        callback = service + "&ticket=" + ticket
        self.assertIn("sso_state_invalid", Client().get(callback)["Location"])
        self.admitted(self.guest.get(callback), "campus-42", "王老师")
        self.assertNotIn(ticket, str(dict(self.guest.session)))
        self.assertIn("sso_state_invalid", self.guest.get(callback)["Location"])
        self.assertEqual(len(server.calls), 1)
        unsigned = f"<LogoutRequest><SessionIndex>{ticket}</SessionIndex></LogoutRequest>"
        response = form(LOGOUT, {"logoutRequest": unsigned})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn(ticket.encode(), response.content)
        self.assertEqual(self.guest.get("/api/me").status_code, 200)

    def test_deployment_revision_replaces_pending_and_approved_requests(self):
        server = self.enterContext(cas_server())
        self.enterContext(self.settings(DEBUG=True, SSO_ALLOW_INSECURE_HTTP=True))
        previous = None
        for label in ("first", "second", "third"):
            config = {
                "providerId": "campus", "displayName": label, "protocol": "cas", "casVersion": "3.0",
                "serverUrl": server.server_url, "displayNameField": "displayName",
                "provisioningMode": "approval", "workspaceIds": [self.workspace.pk],
                "targetWorkspaceId": self.workspace.pk,
            }
            with self.settings(SSO_PROVIDERS=[config]):
                service = self.begin()["service"]
                result = self.guest.get(service + "&ticket=" + server.issue(service))
                self.assertEqual(result["Location"], ORIGIN + "/login?ssoError=sso_approval_pending")
                application = IdentityApplication.objects.get(provider_id="campus")
                self.assertEqual(application.revision_id, provider_for("campus").source.revision)
                self.assertEqual(application.status, "pending")
                self.assertNotEqual(application.pk, previous)
                previous = application.pk
                if label == "second":
                    IdentityApplication.objects.filter(pk=previous).update(status="approved", decided_at=timezone.now())
        self.assertFalse(ExternalIdentity.objects.exists())

    def test_cas_two_service_ticket(self):
        self.cas_login("2.0")

    def test_cas_three_service_ticket(self):
        self.cas_login("3.0")

    def json_endpoints(self, documents):
        def send(request, **kwargs):
            response = requests.Response()
            response.request = request
            response.url = request.url
            response.status_code = 200
            response.headers["Content-Type"] = "application/json"
            response._content = json.dumps(documents[request.url]).encode()
            response._content_consumed = True
            return response

        return self.enterContext(patch("requests.adapters.HTTPAdapter.send", side_effect=send))

    def oidc_login(self, issuer, *, profile_origin=None, **claims):
        op = OidcIssuer(issuer)
        if profile_origin:
            op.metadata["userinfo_endpoint"] = profile_origin + "/oidc/userinfo"
        self.configure("oidc", issuer=issuer, clientId=op.client_id, clientSecret="test-only",
                       allowedAttributes=["groups"], trustedOrigins=[profile_origin] if profile_origin else [])
        documents = {
            issuer + "/.well-known/openid-configuration": op.metadata,
            op.metadata["jwks_uri"]: op.jwks,
            op.metadata["userinfo_endpoint"]: {"sub": "subject", "name": "Campus User"},
        }
        self.json_endpoints(documents)
        query = self.begin()
        self.assertEqual(query["redirect_uri"], BASE + "/callback")
        self.assertEqual(query["code_challenge_method"], "S256")
        documents[op.metadata["token_endpoint"]] = {
            "token_type": "Bearer", "access_token": "test-only",
            "id_token": op.sign(op.id_claims(query["nonce"]) | {"groups": ["faculty", "science"]} | claims),
        }
        self.admitted(self.guest.get(CALLBACK, {"state": query["state"], "code": "ok"}), "subject", "Campus User")
        return op

    def test_fresh_oidc_confirmation_starts_a_fixed_week_even_with_an_old_authentication(self):
        started = timezone.now()
        self.oidc_login("https://id.example.test", auth_time=int((started - timedelta(days=8)).timestamp()))
        sessions = "/api/account/login-sessions"
        row, = self.guest.get(sessions).json()["sessions"]
        confirmed = datetime.fromisoformat(row["authenticatedAt"])
        self.assertGreaterEqual(confirmed, started)
        deadline = confirmed + timedelta(days=7)
        self.assertEqual(IdentityGroupVerification.objects.get().expires_at, deadline)
        with patch("django.utils.timezone.now", return_value=deadline - timedelta(seconds=1)):
            current, = self.guest.get(sessions).json()["sessions"]
            self.assertEqual(current["expiresAt"], deadline.isoformat())
        with patch("django.utils.timezone.now", return_value=deadline):
            expired = self.guest.get("/api/me")
            self.assertEqual(expired.status_code, 401)
            self.assertEqual(expired["X-Centaeris-Expired-Provider"], "campus")

    def test_single_tenant_oidc_with_explicit_graph_profile_origin(self):
        self.oidc_login("https://login.microsoftonline.com/00000000-0000-0000-0000-000000000001/v2.0",
                        profile_origin="https://graph.microsoft.com")

    def test_oidc_org_issuer_and_signed_back_channel_logout(self):
        op = self.oidc_login("https://example.okta.test")
        notice = op.sign(op.logout_claims(), typ="logout+jwt")
        for value in ("invalid", [notice, notice], op.sign(op.logout_claims() | {"aud": "other"})):
            rejected = form(LOGOUT, {"logout_token": value})
            self.contract(rejected, "post", "logout", 400)
            self.assertNotIn(notice.encode(), rejected.content)
        self.assertEqual(self.guest.get("/api/me").status_code, 200)
        self.contract(form(LOGOUT, {"logout_token": notice}), "post", "logout", 200)
        self.assert_signed_out()
        self.assertEqual(form(LOGOUT, {"logout_token": notice}).status_code, 200)

    def test_only_github_token_endpoint_accepts_head_not_found(self):
        token = "https://github.com/login/oauth/access_token"
        self.configure("oauth2", clientId="client", clientSecret="test-only", subjectField="id",
                       authorizeUrl="https://github.com/login/oauth/authorize", tokenUrl=token,
                       userinfoUrl="https://api.github.com/user")
        provider = provider_for("campus")

        def head(url, **kwargs):
            response = requests.Response()
            response.status_code = {provider.authorize_url: 302, provider.userinfo_url: 401}.get(url, 404)
            response._content_consumed = True
            return response

        with patch("requests.Session.head", side_effect=head):
            probe_provider(provider)
            for url in (token + "/typo", "https://elsewhere.example/login/oauth/access_token"):
                with self.assertRaises(SsoRejected):
                    probe_provider(provider.model_copy(update={"token_url": url}))

    def test_github_oauth_binds_numeric_id_and_accepts_renamed_login(self):
        authorize = "https://github.com/login/oauth/authorize"
        token = "https://github.com/login/oauth/access_token"
        profile = "https://api.github.com/user"
        self.configure("oauth2", clientId="client", clientSecret="test-only", authorizeUrl=authorize,
                       tokenUrl=token, userinfoUrl=profile, scope="read:user", subjectField="id",
                       displayNameField="login", tokenEndpointAuthMethod="client_secret_post")
        documents = {
            token: {"access_token": "test-only", "token_type": "bearer"},
            profile: {"id": 13579, "login": "old-login", "name": None},
        }
        calls = self.json_endpoints(documents)
        result = self.post("/api/account/external-identities/campus/link", {"currentPassword": self.password})
        query = dict(parse_qsl(urlsplit(result.json()["authorizationUrl"]).query))
        self.assertIn("ssoNotice=linked", self.browser.get(CALLBACK, {"state": query["state"], "code": "a"})["Location"])
        token_request = calls.call_args_list[0].args[0]
        self.assertEqual(parse_qs(token_request.body)["client_id"], ["client"])
        self.assertNotIn("Authorization", token_request.headers)
        self.assertIn("application/json", token_request.headers["Accept"])
        self.assertEqual(ExternalIdentity.objects.get().subject, "13579")
        documents[profile]["login"] = "new-login"
        result = self.guest.get(CALLBACK, {"state": self.begin()["state"], "code": "b"})
        self.assertEqual(result["Location"], ORIGIN + "/workspaces")
        self.assertEqual(self.guest.get("/api/me").json()["user"]["id"], str(self.user.pk))

    def saml_request(self, *, change=None):
        self.idp = signing_pair()
        cert, key = signing_pair()
        self.configure("saml", idpEntityId=ISSUER, ssoUrl=ISSUER + "/sso", sloUrl=ISSUER + "/slo",
                       idpCertificates=[self.idp[0]], spCertificate=cert, spPrivateKey=key,
                       allowedAttributes=["org.groups"])
        query = self.begin()
        request = XML.to_etree(Utils.decode_base64_and_inflate(query["SAMLRequest"]))
        return {"RelayState": query["RelayState"],
                "SAMLResponse": signed_response(self.idp, request.get("ID"), change=change)}

    def test_fresh_saml_confirmation_respects_the_upstream_session_deadline(self):
        deadline = instant(1200)

        def reuse_session(assertion):
            statement = assertion.find("saml:AuthnStatement", NS)
            statement.set("AuthnInstant", instant(-8 * 86400))
            statement.set("SessionNotOnOrAfter", deadline)

        handoff = form(CALLBACK, self.saml_request(change=reuse_session))
        self.admitted(self.guest.get(handoff["Location"]), "campus-42", "Campus User")
        row, = self.guest.get("/api/account/login-sessions").json()["sessions"]
        self.assertEqual(datetime.fromisoformat(row["expiresAt"]), datetime.fromisoformat(deadline))
        self.assertEqual(IdentityGroupVerification.objects.get().expires_at, datetime.fromisoformat(deadline))

    def test_saml_metadata_and_post_are_bound_to_original_browser(self):
        fields = self.saml_request()
        metadata = Client().get(PATH + "/metadata")
        self.contract(metadata, "get", "metadata", 200)
        self.assertEqual(XML.to_etree(metadata.content).get("entityID"), BASE + "/metadata")
        self.assertNotIn(b"PRIVATE KEY", metadata.content)
        handoff = form(CALLBACK, fields)
        self.contract(handoff, "post", "callback", 303)
        self.assertIn("no-store", handoff["Cache-Control"])
        self.assertEqual(handoff["Referrer-Policy"], "no-referrer")
        callback = handoff["Location"]
        self.assertEqual(callback, BASE + "/callback?" + urlencode({"state": fields["RelayState"]}))
        self.assertNotIn(fields["SAMLResponse"], callback)
        self.contract(form(CALLBACK, fields), "post", "callback", 400)
        self.assertIn("sso_state_invalid", Client().get(callback)["Location"])
        self.assertFalse(ExternalIdentity.objects.exists())
        self.admitted(self.guest.get(callback), "campus-42", "Campus User")
        self.assertIn("sso_state_invalid", self.guest.get(callback)["Location"])
        params = signed_logout(self.idp)
        self.contract(Client().get(LOGOUT, params | {"Signature": "invalid"}), "get", "logout", 400)
        self.assertEqual(self.guest.get("/api/me").status_code, 200)
        response = Client().get(LOGOUT, params)
        self.contract(response, "get", "logout", 302)
        self.assertEqual(response["Location"].split("?")[0], ISSUER + "/slo")
        self.assert_signed_out()

    def test_revocation_during_saml_verification_prevents_handoff(self):
        fields = self.saml_request()
        verify = SamlAdapter.verify_response

        def revoke(adapter, response, request_id):
            principal = verify(adapter, response, request_id)
            revoke_provider_sessions("campus", actor_id=self.user.pk)
            return principal

        with patch.object(SamlAdapter, "verify_response", revoke):
            self.contract(form(CALLBACK, fields, HTTP_ACCEPT="text/html"), "post", "callback", 400)
        self.assertFalse(SamlExchange.objects.filter(encrypted_result__isnull=False).exists())
        self.assert_signed_out()

    def test_saml_logout_before_first_redemption_blocks_account_creation(self):
        handoff = form(CALLBACK, self.saml_request())
        self.assertEqual(handoff.status_code, 303)
        self.assertEqual(Client().get(LOGOUT, signed_logout(self.idp)).status_code, 302)
        self.assertIn("sso_state_invalid", self.guest.get(handoff["Location"])["Location"])
        self.assertFalse(ExternalIdentity.objects.exists())
        self.assert_signed_out()

    def test_failed_saml_navigation_returns_to_login_in_original_browser(self):
        data = self.saml_request() | {"SAMLResponse": "invalid"}
        handoff = form(CALLBACK, data, HTTP_ACCEPT="text/html")
        self.assertEqual(handoff.status_code, 303)
        self.assertEqual(self.guest.get(handoff["Location"])["Location"],
                         ORIGIN + "/login?ssoError=sso_authorization_failed")
        self.assertFalse(ExternalIdentity.objects.exists())

    def test_expired_saml_navigation_requires_a_matching_response_and_never_signs_in(self):
        fields = self.saml_request()
        expired = timezone.now() - timedelta(seconds=1)
        SsoAuthorizationAttempt.objects.update(expires_at=expired)
        SamlExchange.objects.update(expires_at=expired)
        self.contract(form(CALLBACK, fields), "post", "callback", 400)
        for changes in ({"RelayState": "unknown"}, {"SAMLResponse": "invalid"},
                        {"SAMLResponse": signed_response(self.idp, "_other")}, {"extra": "field"}):
            result = form(CALLBACK, fields | changes, HTTP_ACCEPT="text/html")
            self.contract(result, "post", "callback", 400)
            self.assertEqual(result.json(), {"error": "sso_authorization_failed"})
        result = form(CALLBACK, fields, HTTP_SEC_FETCH_DEST="document")
        self.contract(result, "post", "callback", 303)
        self.assertEqual(result["Location"], ORIGIN + "/login?ssoError=sso_state_invalid")
        self.assertIn("no-store", result["Cache-Control"])
        self.assertEqual(result["Referrer-Policy"], "no-referrer")
        self.assertFalse(SamlExchange.objects.filter(encrypted_result__isnull=False).exists())
        self.assertFalse(ExternalIdentity.objects.exists())
        self.assert_signed_out()

    def test_saml_rejects_ambiguous_form_and_invalid_or_unrelated_response(self):
        fields = self.saml_request()
        self.contract(form(CALLBACK + "?RelayState=extra", fields), "post", "callback", 400)
        self.contract(Client().post(CALLBACK, fields), "post", "callback", 400)
        for extra in ({"unknown": "field"}, {"RelayState": [fields["RelayState"]] * 2},
                      {"SAMLResponse": "invalid"}, {"SAMLResponse": signed_response(self.idp, "_other")}):
            response = form(CALLBACK, fields | extra)
            self.assertEqual(response.status_code, 400)
            self.assertNotIn(fields["RelayState"].encode(), response.content)
            self.assertNotIn(b"campus-42", response.content)
        self.assertFalse(ExternalIdentity.objects.exists())
        self.assertEqual(form(CALLBACK, fields).status_code, 303)
