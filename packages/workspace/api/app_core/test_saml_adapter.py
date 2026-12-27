"""Local IdP fixtures use disposable signing keys and OneLogin's XML and Redirect bindings."""
from base64 import b64decode, b64encode
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
from threading import Thread
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.test import RequestFactory, SimpleTestCase, override_settings
from onelogin.saml2.auth import OneLogin_Saml2_Auth as Auth
from onelogin.saml2.constants import OneLogin_Saml2_Constants as SAML
from onelogin.saml2.utils import OneLogin_Saml2_Utils as Utils
from onelogin.saml2.xml_utils import OneLogin_Saml2_XML as XML

from .identity_contract import SsoRejected, VerifiedLogout
from .protocol_config import SamlProvider
from .saml_adapter import SamlAdapter, probe_saml


ORIGIN = "https://workspace.example.test:8443"
BASE = ORIGIN + "/api/sso/campus"
ISSUER = "https://login.example.test"
NS = SAML.NSMAP


def signing_pair(*, days=1):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "Synthetic signer")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(days=days)).sign(key, hashes.SHA256()))
    return (cert.public_bytes(serialization.Encoding.PEM).decode(),
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()).decode())


def instant(offset=0):
    return Utils.parse_time_to_SAML(Utils.now() + offset)


def signed_response(pair, request_id, *, base=BASE, issuer=ISSUER, subject="campus-42",
                    change=None, algorithm=SAML.RSA_SHA256, digest=SAML.SHA256):
    now, expiry = instant(), instant(180)
    assertion = XML.to_etree(f"""
    <saml:Assertion xmlns:saml="{SAML.NS_SAML}" ID="_assertion" IssueInstant="{now}" Version="2.0">
      <saml:Issuer>{issuer}</saml:Issuer>
      <saml:Subject>
        <saml:NameID Format="{SAML.NAMEID_PERSISTENT}">{subject}</saml:NameID>
        <saml:SubjectConfirmation Method="{SAML.CM_BEARER}">
          <saml:SubjectConfirmationData InResponseTo="{request_id}" NotOnOrAfter="{expiry}"
                                        Recipient="{base}/callback"/>
        </saml:SubjectConfirmation>
      </saml:Subject>
      <saml:Conditions NotBefore="{instant(-10)}" NotOnOrAfter="{expiry}">
        <saml:AudienceRestriction><saml:Audience>{base}/metadata</saml:Audience></saml:AudienceRestriction>
      </saml:Conditions>
      <saml:AuthnStatement AuthnInstant="{now}" SessionIndex="session-one" SessionNotOnOrAfter="{instant(1200)}">
        <saml:AuthnContext><saml:AuthnContextClassRef>{SAML.AC_PASSWORD}</saml:AuthnContextClassRef></saml:AuthnContext>
      </saml:AuthnStatement>
      <saml:AttributeStatement>
        <saml:Attribute Name="name"><saml:AttributeValue>Campus User</saml:AttributeValue></saml:Attribute>
        <saml:Attribute Name="org.groups">
          <saml:AttributeValue>faculty</saml:AttributeValue><saml:AttributeValue>science</saml:AttributeValue>
        </saml:Attribute>
        <saml:Attribute Name="private"><saml:AttributeValue>private-marker</saml:AttributeValue></saml:Attribute>
      </saml:AttributeStatement>
    </saml:Assertion>""")
    if change:
        change(assertion)
    body = Utils.add_sign(assertion, pair[1], pair[0], sign_algorithm=algorithm, digest_algorithm=digest)
    envelope = f"""
    <samlp:Response xmlns:samlp="{SAML.NS_SAMLP}" xmlns:saml="{SAML.NS_SAML}"
      ID="_response" Version="2.0" IssueInstant="{now}" Destination="{base}/callback" InResponseTo="{request_id}">
      <saml:Issuer>{issuer}</saml:Issuer>
      <samlp:Status><samlp:StatusCode Value="{SAML.STATUS_SUCCESS}"/></samlp:Status>
      {body.decode()}
    </samlp:Response>"""
    return b64encode(envelope.encode()).decode()


def idp_client(pair, base, issuer, sp_certificate=None):
    return Auth({}, {
        "sp": {"entityId": issuer, "assertionConsumerService": {"url": ISSUER + "/acs"},
               "x509cert": pair[0], "privateKey": pair[1]},
        "idp": {"entityId": base + "/metadata", "singleSignOnService": {"url": base + "/login"},
                "x509cert": sp_certificate or ""},
        "security": {"wantMessagesSigned": bool(sp_certificate), "allowSingleLabelDomains": True},
    })


def signed_logout(pair, *, base=BASE, issuer=ISSUER, issued=None, destination=None):
    request = f"""
    <samlp:LogoutRequest xmlns:samlp="{SAML.NS_SAMLP}" xmlns:saml="{SAML.NS_SAML}" ID="_logout"
      Version="2.0" IssueInstant="{issued or instant()}" Destination="{destination or base + '/logout'}">
      <saml:Issuer>{issuer}</saml:Issuer>
      <saml:NameID Format="{SAML.NAMEID_PERSISTENT}">campus-42</saml:NameID>
      <samlp:SessionIndex>session-one</samlp:SessionIndex>
    </samlp:LogoutRequest>"""
    params = {"SAMLRequest": Utils.deflate_and_base64_encode(request), "RelayState": "opaque"}
    idp_client(pair, base, issuer).add_request_signature(params)
    return params


@override_settings(WEB_ORIGIN=ORIGIN)
class SamlAdapterTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.idp, cls.sp, cls.other = signing_pair(), signing_pair(), signing_pair()
        cls.config = {
            "providerId": "campus", "displayName": "Campus", "protocol": "saml",
            "idpEntityId": ISSUER, "ssoUrl": ISSUER + "/sso", "sloUrl": ISSUER + "/slo",
            "idpCertificates": [cls.idp[0]], "spCertificate": cls.sp[0], "spPrivateKey": cls.sp[1],
            "allowedAttributes": ["org.groups"],
        }
        cls.adapter = SamlAdapter(SamlProvider.model_validate(cls.config))

    def test_probe_sends_only_head_and_does_not_follow_redirects(self):
        calls = []

        class Handler(BaseHTTPRequestHandler):
            def do_HEAD(self):
                calls.append((self.path, self.headers.get("Authorization"), self.headers.get("Cookie")))
                self.send_response(self.server.response_status)
                self.send_header("Location", "/another")
                self.end_headers()

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            server.response_status = 302
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/sso"
                provider = self.adapter.provider.model_copy(update={"sso_url": url})
                probe_saml(provider)
                server.response_status = 500
                with self.assertRaises(SsoRejected) as error:
                    probe_saml(provider)
                self.assertEqual(error.exception.code, "identity_provider_connection_failed")
                self.assertEqual(calls, [("/sso", None, None)] * 2)
            finally:
                server.shutdown()
                thread.join()

    def test_signing_configuration_rejects_missing_unusable_and_mismatched_keys(self):
        for changes in ({"spPrivateKey": None}, {"spPrivateKey": self.other[1]}, {"idpCertificates": ["invalid"]},
                        {"idpCertificates": []}, {"idpCertificates": [self.idp[0], self.idp[0]]}):
            with self.assertRaises(ValueError) as failure:
                SamlProvider.model_validate({**self.config, **changes})
            self.assertNotIn("PRIVATE KEY", str(failure.exception))

    def test_metadata_and_signed_authn_request_agree_on_post_callback(self):
        metadata = self.adapter.metadata()
        self.assertNotIn("PRIVATE KEY", metadata)
        entity = XML.to_etree(metadata)
        self.assertEqual(entity.get("entityID"), BASE + "/metadata")
        descriptor = entity.find("md:SPSSODescriptor", NS)
        self.assertEqual(descriptor.get("WantAssertionsSigned"), "true")
        acs = descriptor.find("md:AssertionConsumerService", NS)
        self.assertEqual(acs.get("Binding"), SAML.BINDING_HTTP_POST)
        self.assertEqual(acs.get("Location"), BASE + "/callback")
        self.assertEqual(descriptor.find("md:SingleLogoutService", NS).get("Location"), BASE + "/logout")
        url, request_id = self.adapter.start("opaque")
        self.assertEqual(url.split("?")[0], self.config["ssoUrl"])
        params = dict(parse_qsl(urlsplit(url).query))
        self.assertEqual(params["RelayState"], "opaque")
        self.assertEqual(params["SigAlg"], SAML.RSA_SHA256)
        self.assertTrue(idp_client(self.idp, BASE, ISSUER, self.sp[0]).validate_request_signature(params))
        request = XML.to_etree(Utils.decode_base64_and_inflate(params["SAMLRequest"]))
        self.assertEqual(request.get("ID"), request_id)
        self.assertEqual(request.get("AssertionConsumerServiceURL"), acs.get("Location"))
        self.assertEqual(request.findtext("saml:Issuer", namespaces=NS), entity.get("entityID"))

    def test_pinned_certificates_are_rechecked_after_startup(self):
        replacement = signing_pair(days=5)
        provider = SamlProvider.model_validate({
            **self.config, "idpCertificates": [self.idp[0], replacement[0]],
            "spCertificate": None, "spPrivateKey": None,
        })
        with patch("app_core.saml_adapter.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now(UTC) + timedelta(days=2)
            adapter = SamlAdapter(provider)
            with self.assertRaises(SsoRejected):
                SamlAdapter(self.adapter.provider)
            clock.now.return_value = datetime.now(UTC) + timedelta(days=6)
            with self.assertRaises(SsoRejected):
                SamlAdapter(provider)
        with self.assertRaises(SsoRejected):
            adapter.verify_response(signed_response(self.idp, "_rotation"), "_rotation")
        self.assertEqual(adapter.verify_response(signed_response(replacement, "_rotation"), "_rotation").subject,
                         "campus-42")

    def test_signed_assertion_preserves_session_and_only_configured_attributes_during_rotation(self):
        provider = SamlProvider.model_validate({
            **self.config, "idpCertificates": [self.other[0], self.idp[0]],
            "spCertificate": None, "spPrivateKey": None, "sloUrl": None,
        })
        adapter = SamlAdapter(provider)
        self.assertNotIn("SingleLogoutService", adapter.metadata())
        _, request_id = adapter.start("opaque")
        for pin in (self.idp, self.other):
            identity = adapter.verify_response(signed_response(pin, request_id), request_id)
            self.assertEqual(identity.subject, "campus-42")
            self.assertEqual(identity.display_name, "Campus User")
            self.assertEqual(identity.attributes, (("org.groups", ("faculty", "science")),))
            self.assertEqual(identity.upstream_session_id, "session-one")
            self.assertGreater(identity.expires_at, identity.authenticated_at + timedelta(minutes=15))
            self.assertNotIn(identity.subject, repr(identity))

    def test_strict_bindings_are_required_even_on_validly_signed_assertions(self):
        for tag, attribute, value in (
            ("SubjectConfirmationData", "InResponseTo", None), ("SubjectConfirmationData", "Recipient", None),
            ("SubjectConfirmationData", "Recipient", BASE + "/callback/extra"),
            ("SubjectConfirmationData", "NotOnOrAfter", None), ("Conditions", "NotBefore", instant(30)),
            ("Conditions", "NotOnOrAfter", instant(-1)), ("NameID", "Format", SAML.NAMEID_TRANSIENT),
            ("AuthnStatement", "SessionNotOnOrAfter", instant(-30)), ("Attribute", "Name", "nameId"),
        ):
            def change(assertion):
                node = assertion.find(".//saml:" + tag, NS)
                if value is None:
                    del node.attrib[attribute]
                else:
                    node.set(attribute, value)

            with self.subTest(tag=tag, attribute=attribute, value=value), self.assertRaises(SsoRejected):
                self.adapter.verify_response(signed_response(self.idp, "_request", change=change), "_request")

    def test_missing_audience_and_empty_multi_value_are_not_accepted_as_valid_claims(self):
        def no_audience(assertion):
            condition = assertion.find("saml:Conditions", NS)
            condition.remove(condition.find("saml:AudienceRestriction", NS))

        with self.assertRaises(SsoRejected):
            self.adapter.verify_response(signed_response(self.idp, "_request", change=no_audience), "_request")

        def empty_value(assertion):
            assertion.find(".//saml:Attribute[@Name='org.groups']/saml:AttributeValue", NS).clear()

        result = self.adapter.verify_response(signed_response(self.idp, "_request", change=empty_value), "_request")
        self.assertEqual(result.attributes, ())
        self.assertEqual(result.invalid_attributes, frozenset({"org.groups"}))

    def test_malformed_encoded_assertion_and_error_details_stay_private(self):
        encoded = signed_response(self.idp, "_request")
        other = b64decode(encoded).replace(b"campus-42", b"private-marker")
        encrypted = b64decode(encoded).replace(b"saml:Assertion", b"saml:EncryptedAssertion")
        stream = StringIO()
        with redirect_stdout(stream), redirect_stderr(stream), self.assertNoLogs(level="INFO"):
            for bad in (encoded + "!", b64encode(other).decode(), b64encode(encrypted).decode()):
                with self.assertRaises(SsoRejected) as failure:
                    self.adapter.verify_response(bad, "_request")
                self.assertNotIn("private-marker", str(failure.exception))
        self.assertNotIn("private-marker", stream.getvalue())

    def test_unsigned_untrusted_altered_or_misdirected_responses_fail_closed(self):
        original = b64decode(signed_response(self.idp, "_request"))
        root = XML.to_etree(original)
        signature = root.find(".//ds:Signature", NS)
        signature.getparent().remove(signature)
        unsigned = XML.to_string(root)
        for bad in (
            b64encode(unsigned), b64encode(Utils.add_sign(unsigned, self.idp[1], self.idp[0])),
            signed_response(self.other, "_request"), signed_response(self.idp, "_other"),
            signed_response(self.idp, "_request", issuer="other"),
            signed_response(self.idp, "_request", change=lambda a: a.find(".//saml:Audience", NS).clear()),
            signed_response(self.idp, "_request", algorithm=SAML.RSA_SHA1),
            signed_response(self.idp, "_request", digest=SAML.SHA1),
            b64encode(original.replace(b"campus-42", b"campus-43")),
            b64encode(original.replace(b'/callback"', b'/callback/extra"', 1)),
            b64encode(original.replace(b' InResponseTo="_request"', b'', 1)),
            b64encode(b"<!DOCTYPE invalid><invalid/>"), "invalid",
        ):
            with self.assertRaises(SsoRejected) as failure:
                self.adapter.verify_response(bad.decode() if isinstance(bad, bytes) else bad, "_request")
            self.assertEqual(failure.exception.code, "sso_authorization_failed")
            self.assertNotIn("private-marker", str(failure.exception))

    def test_logout_requires_a_fresh_signed_request_and_routes_only_to_configured_idp(self):
        factory = RequestFactory()
        valid = signed_logout(self.idp)
        notice, redirect = self.adapter.verify_logout(factory.get("/logout", valid))
        self.assertEqual(notice, VerifiedLogout("campus", "_logout", "session-one", "campus-42"))
        self.assertEqual(redirect.split("?")[0], self.config["sloUrl"])
        params = dict(parse_qsl(urlsplit(redirect).query))
        self.assertEqual(params["RelayState"], valid["RelayState"])
        self.assertTrue(idp_client(self.idp, BASE, ISSUER, self.sp[0]).validate_response_signature(params))
        response = XML.to_etree(Utils.decode_base64_and_inflate(params["SAMLResponse"]))
        self.assertEqual(response.get("InResponseTo"), "_logout")
        request = factory.get("/logout", valid)
        encoded = request.META["QUERY_STRING"]
        for raw in (encoded.replace("SAMLRequest=", "%53AMLRequest="), encoded.replace("%3A", "%3a")):
            with self.assertRaises(SsoRejected):
                self.adapter.verify_logout(factory.get("/logout?" + raw))
        for params in (
            signed_logout(self.other), signed_logout(self.idp, issued=instant(-360)),
            signed_logout(self.idp, destination=BASE + "/logout/extra"), signed_logout(self.idp, issuer="other"),
            {**valid, "Signature": ""}, {**valid, "SigAlg": SAML.RSA_SHA1},
            {**valid, "RelayState": "tampered"}, {**valid, "Signature": [valid["Signature"]] * 2},
            {**valid, "unexpected": "value"},
        ):
            with self.assertRaises(SsoRejected) as failure:
                self.adapter.verify_logout(factory.get("/logout", params))
            self.assertEqual(failure.exception.code, "sso_logout_invalid")
