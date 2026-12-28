"""Exercise Django state, Authlib requests and real signed tokens without a database or network."""
from datetime import UTC, datetime
import json
import logging
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import requests
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from django.contrib.sessions.backends.signed_cookies import SessionStore
from django.test import RequestFactory, SimpleTestCase, override_settings
from joserfc import jwt
from joserfc.jwk import RSAKey

from .identity_contract import SsoRejected
from .oidc_adapter import OidcAdapter, probe_oidc, verify_logout
from .protocol_config import OidcProvider
from .sso_logging import configure_oauth_logging


class OidcIssuer:
    def __init__(self, issuer="https://id.example.test", client_id="client"):
        self.issuer = issuer
        self.client_id = client_id
        self.key = RSAKey.generate_key(2048)
        self.key.ensure_kid()
        self.jwks = {"keys": [self.key.as_dict(private=False)]}
        self.metadata = {
            "issuer": issuer, "authorization_endpoint": issuer + "/authorize",
            "token_endpoint": issuer + "/token", "userinfo_endpoint": issuer + "/profile",
            "jwks_uri": issuer + "/keys", "id_token_signing_alg_values_supported": ["RS256"],
            "response_types_supported": ["code"], "subject_types_supported": ["public"],
            "code_challenge_methods_supported": ["S256"],
        }

    def sign(self, claims, *, typ="JWT"):
        return jwt.encode({"typ": typ, "alg": "RS256", "kid": self.key.kid}, claims, self.key)

    def id_claims(self, nonce):
        now = int(time.time())
        return {"iss": self.issuer, "aud": self.client_id, "sub": "subject", "sid": "session",
                "nonce": nonce, "iat": now, "auth_time": now - 30, "exp": now + 300}

    def logout_claims(self):
        now = int(time.time())
        return {"iss": self.issuer, "aud": self.client_id, "sid": "session", "jti": "receipt",
                "iat": now, "exp": now + 120, "events": {"http://schemas.openid.net/event/backchannel-logout": {}}}


@override_settings(WEB_ORIGIN="https://web.example.test")
class OidcTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.op = OidcIssuer("https://id.example.test/tenant")
        cls.old = OidcIssuer(cls.op.issuer)

    def setUp(self):
        self.provider = OidcProvider.model_validate({
            "providerId": "test-oidc", "protocol": "oidc", "displayName": "Example", "issuer": self.op.issuer,
            "clientId": self.op.client_id, "clientSecret": "synthetic-secret", "allowedAttributes": ["groups"],
        })
        self.factory = RequestFactory()
        self.discovery = self.op.issuer + "/.well-known/openid-configuration"
        self.documents = {
            self.discovery: self.op.metadata.copy(),
            self.op.metadata["jwks_uri"]: self.op.jwks,
            self.op.metadata["userinfo_endpoint"]: {"sub": "subject", "name": "Alex", "groups": ["A"]},
        }
        self.calls = []
        self.redirect_url = None
        self.enterContext(patch("requests.adapters.HTTPAdapter.send", side_effect=self.send))

    def send(self, request, **kwargs):
        self.calls.append((request, kwargs))
        response = requests.Response()
        response.url = request.url
        response.request = request
        response.status_code = 200
        if request.url == self.redirect_url:
            response.status_code = 307
            response.headers["Location"] = "https://elsewhere.example.test/"
        body = self.documents[request.url]
        if callable(body):
            body = body()
        response._content = json.dumps(body).encode()
        response._content_consumed = True
        return response

    def start(self):
        request = self.factory.get("/")
        request.session = SessionStore()
        adapter = OidcAdapter(self.provider).prepare()
        target = adapter.authorize(request, "test-state")
        self.assertNotIn("synthetic-secret", target)
        self.params = parse_qs(urlsplit(target).query)
        claims = self.op.id_claims(self.params["nonce"][0])
        self.token = {"access_token": "private-bearer", "token_type": "Bearer", "id_token": self.op.sign(claims)}
        self.documents[self.op.metadata["token_endpoint"]] = self.token
        self.callback = self.factory.get("/", {"state": "test-state", "code": "private-code"})
        self.callback.session = request.session
        return claims

    def test_code_flow_pkce_signed_session_and_profile(self):
        claims = self.start()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.params["state"], ["test-state"])
        self.assertEqual(self.params["response_type"], ["code"])
        self.assertEqual(self.params["code_challenge_method"], ["S256"])
        self.assertEqual(self.params["redirect_uri"], ["https://web.example.test/api/sso/test-oidc/callback"])
        identity = OidcAdapter(self.provider).verify(self.callback)
        self.assertEqual((identity.subject, identity.display_name, identity.upstream_session_id),
                         ("subject", "Alex", "session"))
        self.assertEqual(identity.attributes, (("groups", ("A",)),))
        self.assertEqual(identity.authenticated_at, datetime.fromtimestamp(claims["auth_time"], UTC))
        self.assertIsNone(identity.expires_at)
        token_request, = [r for r, _ in self.calls if r.method == "POST"]
        body = parse_qs(token_request.body)
        self.assertEqual(body["grant_type"], ["authorization_code"])
        self.assertEqual(body["code"], ["private-code"])
        self.assertEqual(self.params["code_challenge"], [create_s256_code_challenge(body["code_verifier"][0])])
        self.assertTrue(token_request.headers["Authorization"].startswith("Basic "))
        for request, kwargs in self.calls:
            self.assertTrue(kwargs["timeout"])
            if request.url == self.op.metadata["userinfo_endpoint"]:
                self.assertEqual(request.headers["Authorization"], "Bearer private-bearer")
            elif request.method == "GET":
                self.assertNotIn("Authorization", request.headers)
        with self.assertRaises(SsoRejected):
            OidcAdapter(self.provider).verify(self.callback)

    def test_cancel_discard_and_mismatched_callback_issuer_never_exchange_code(self):
        self.start()
        adapter = OidcAdapter(self.provider)
        for values, expected in (({"error": "access_denied"}, "sso_cancelled"),
                                 ({"iss": "https://untrusted.example.test"}, "sso_state_invalid"),
                                 ({"code": "duplicate"}, "sso_state_invalid")):
            request = self.factory.get("/", {"state": "test-state", "code": "private-code"})
            request.session = self.callback.session
            request.GET = request.GET.copy()
            request.GET.update(values)
            with self.assertRaises(SsoRejected) as error:
                adapter.verify(request)
            self.assertEqual(error.exception.code, expected)
        adapter.discard(self.callback)
        with self.assertRaises(SsoRejected):
            adapter.verify(self.callback)
        self.assertEqual(len(self.calls), 1)

    def test_invalid_discovery_is_rejected_before_following_endpoints(self):
        for changes in (
            {"issuer": self.op.issuer + "/"}, {"token_endpoint": "https://attacker.example.test"},
            {"jwks_uri": "http://id.example.test/keys"}, {"userinfo_endpoint": "https://id.example.test:8443/info"},
            {"authorization_endpoint": "https://id.example.test/auth?state=override"},
            {"id_token_signing_alg_values_supported": ["none", "HS256"]},
            {"id_token_signing_alg_values_supported": ["RS256", 5]}, {"subject_types_supported": ["wrong"]},
            {"code_challenge_methods_supported": ["plain"]}, {"response_types_supported": ["id_token"]},
        ):
            with self.subTest(changes=changes):
                self.documents[self.discovery] = self.op.metadata | changes
                with self.assertRaises(SsoRejected) as error:
                    probe_oidc(self.provider)
                self.assertEqual((error.exception.code, error.exception.status),
                                 ("identity_provider_connection_failed", 502))
        self.assertEqual({r.url for r, _ in self.calls}, {self.discovery})

    def test_explicitly_trusted_cross_origin_keys_and_untrusted_metadata_overrides(self):
        self.provider = self.provider.model_copy(update={"trusted_origins": ["https://keys.example.test"]})
        keys = "https://keys.example.test/current"
        self.documents[keys] = self.op.jwks
        self.documents[self.discovery].update(jwks_uri=keys, jwks=self.old.jwks, verify=False, trust_env=True)
        probe_oidc(self.provider)
        self.assertEqual([r.url for r, _ in self.calls], [self.discovery, keys])
        self.assertTrue(all(kwargs["verify"] for _, kwargs in self.calls))

    def test_redirects_never_receive_secrets_or_codes(self):
        for url in (self.discovery, self.op.metadata["token_endpoint"], self.op.metadata["jwks_uri"],
                    self.op.metadata["userinfo_endpoint"]):
            with self.subTest(url=url):
                self.start()
                self.redirect_url = url
                with self.assertRaises(SsoRejected):
                    OidcAdapter(self.provider).verify(self.callback)
                self.assertEqual(self.calls[-1][0].url, url)
                self.redirect_url = None

    def test_invalid_id_token_claims_and_signature(self):
        now = int(time.time())
        for changes in (
            {"iss": "wrong"}, {"aud": "wrong", "azp": "client"}, {"aud": ["client", "other"]},
            {"azp": "wrong"}, {"iat": now + 300}, {"iat": now - 900, "auth_time": now - 950},
            {"exp": now - 5}, {"exp": True}, {"exp": 10**25}, {"nonce": "wrong", "nonce_supported": False},
            {"sub": 123}, {"sid": ""}, {"auth_time": now + 300}, {"at_hash": "wrong"},
        ):
            with self.subTest(changes=changes):
                claims = self.start()
                self.token["id_token"] = self.op.sign(claims | changes)
                with self.assertRaises(SsoRejected):
                    OidcAdapter(self.provider).verify(self.callback)
        claims = self.start()
        self.token["id_token"] = self.old.sign(claims)
        with self.assertRaises(SsoRejected):
            OidcAdapter(self.provider).verify(self.callback)

    def test_id_token_must_still_be_valid_after_fetching_userinfo(self):
        claims = self.start()

        def delayed_profile():
            expired = datetime.fromtimestamp(claims["exp"], UTC)
            self.enterContext(patch("django.utils.timezone.now", return_value=expired))
            return {"sub": "subject", "name": "Alex"}

        self.documents[self.op.metadata["userinfo_endpoint"]] = delayed_profile
        with self.assertRaises(SsoRejected):
            OidcAdapter(self.provider).verify(self.callback)

    def test_wrong_signature_with_matching_key_id_is_rejected_for_login_and_logout(self):
        claims = self.start()
        self.documents[self.op.metadata["jwks_uri"]] = {
            "keys": [self.old.jwks["keys"][0] | {"kid": self.op.key.kid}],
        }
        self.token["id_token"] = self.op.sign(claims)
        with self.assertRaises(SsoRejected):
            OidcAdapter(self.provider).verify(self.callback)
        with self.assertRaises(SsoRejected):
            verify_logout(self.provider, self.op.sign(self.op.logout_claims()))

    def test_provider_advertising_issuer_parameter_must_send_it_before_code_exchange(self):
        self.documents[self.discovery]["authorization_response_iss_parameter_supported"] = True
        self.start()
        with self.assertRaises(SsoRejected):
            OidcAdapter(self.provider).verify(self.callback)
        self.assertEqual({r.url for r, _ in self.calls}, {self.discovery})

    def test_provider_error_and_debug_logging_do_not_reveal_credentials(self):
        configure_oauth_logging()

        def fail():
            logging.getLogger("urllib3.connectionpool").debug("private-code in request")
            raise requests.Timeout("private-bearer in upstream exception")

        with self.assertNoLogs("authlib", "DEBUG"), self.assertNoLogs("urllib3", "DEBUG"):
            self.start()
            self.documents[self.op.metadata["token_endpoint"]] = fail
            with self.assertRaises(SsoRejected) as error:
                OidcAdapter(self.provider).verify(self.callback)
        self.assertEqual(error.exception.code, "sso_authorization_failed")
        self.assertNotIn("private-", str(error.exception))

    def test_signed_profile_when_userinfo_is_unavailable(self):
        del self.documents[self.discovery]["userinfo_endpoint"]
        claims = self.start()
        self.token["id_token"] = self.op.sign(claims | {"name": "Taylor"})
        verified = OidcAdapter(self.provider).verify(self.callback)
        self.assertEqual((verified.subject, verified.display_name), ("subject", "Taylor"))

    def test_missing_id_token_or_wrong_userinfo_subject(self):
        self.start()
        del self.token["id_token"]
        self.token["userinfo"] = {"sub": "injected"}
        with self.assertRaises(SsoRejected):
            OidcAdapter(self.provider).verify(self.callback)
        self.start()
        self.documents[self.op.metadata["userinfo_endpoint"]] = {"sub": "wrong"}
        with self.assertRaises(SsoRejected):
            OidcAdapter(self.provider).verify(self.callback)

    def test_rotated_jwks_for_login_and_logout(self):
        for logout in (False, True):
            keys = iter([self.old.jwks, self.op.jwks])
            self.documents[self.op.metadata["jwks_uri"]] = lambda: next(keys)
            if logout:
                verified = verify_logout(self.provider, self.op.sign(self.op.logout_claims(), typ="logout+jwt"))
                self.assertEqual(verified.notification_id, "receipt")
            else:
                self.start()
                verified = OidcAdapter(self.provider).verify(self.callback)
            self.assertEqual(verified.upstream_session_id, "session")

    def test_logout_by_session_subject_or_both(self):
        claims = self.op.logout_claims()
        del claims["sid"]
        for scope in ({"sid": "s"}, {"sub": "u"}, {"sid": "s", "sub": "u"}):
            notice = verify_logout(self.provider, self.op.sign(claims | scope))
            self.assertEqual((notice.subject, notice.upstream_session_id), (scope.get("sub"), scope.get("sid")))

    def test_logout_requires_signed_fresh_scoped_event_without_nonce(self):
        claims = self.op.logout_claims()
        invalid = [self.old.sign(claims), self.op.sign(claims, typ="at+jwt"), "not-a-jwt"]
        for name in claims:
            invalid.append(self.op.sign({k: v for k, v in claims.items() if k != name}))
        for changes in (
            {"events": {}}, {"events": {"http://schemas.openid.net/event/backchannel-logout": True}},
            {"jti": ""}, {"nonce": None}, {"iss": "wrong"}, {"aud": ["wrong"]}, {"exp": 1},
            {"iat": claims["iat"] + 900}, {"sid": None, "sub": "subject"}, {"sub": 3},
        ):
            invalid.append(self.op.sign(claims | changes))
        for index, token in enumerate(invalid):
            with self.subTest(index=index), self.assertRaises(SsoRejected) as error:
                verify_logout(self.provider, token)
            self.assertEqual(error.exception.code, "sso_logout_invalid")
