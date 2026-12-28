"""SAML Web SSO (Redirect → POST) and signed IdP-initiated Redirect logout."""
from base64 import b64decode
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import requests
from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.conf import settings
from onelogin.saml2.auth import OneLogin_Saml2_Auth as Auth
from onelogin.saml2.constants import OneLogin_Saml2_Constants as SAML
from onelogin.saml2.response import OneLogin_Saml2_Response as Response
from onelogin.saml2.settings import OneLogin_Saml2_Settings as Settings
from onelogin.saml2.xml_utils import OneLogin_Saml2_XML as XML

from .identity_contract import SsoRejected, VerifiedIdentity, VerifiedLogout
from .oauth_adapter import verified_profile
from .sso_logging import private_oauth_transport


SIGNATURE_METHODS = {SAML.RSA_SHA256, SAML.RSA_SHA384, SAML.RSA_SHA512}
DIGEST_METHODS = {SAML.SHA256, SAML.SHA384, SAML.SHA512}
NS = SAML.NSMAP


def _certificate(pem):
    cert = x509.load_pem_x509_certificate(pem.encode())
    key = cert.public_key()
    if (not isinstance(key, rsa.RSAPublicKey) or key.key_size < 2048
            or "".join(pem.split()) != "".join(cert.public_bytes(serialization.Encoding.PEM).decode().split())):
        raise ValueError
    return cert


def _current_signers(provider):
    pins = provider.idp_certificates
    certs = [_certificate(pin) for pin in pins]
    if not 1 <= len(pins) <= 2 or len({cert.public_key().public_numbers() for cert in certs}) != len(pins):
        raise ValueError
    now = datetime.now(UTC)
    current = [pin for pin, cert in zip(pins, certs) if cert.not_valid_before_utc <= now < cert.not_valid_after_utc]
    if not current:
        raise ValueError
    if provider.sp_certificate:
        sp = _certificate(provider.sp_certificate)
        if not sp.not_valid_before_utc <= now < sp.not_valid_after_utc:
            raise ValueError
    return current


def validate_saml_keys(provider) -> None:
    try:
        _current_signers(provider)
        if provider.sp_certificate is None and provider.sp_private_key is None:
            return
        public_key = _certificate(provider.sp_certificate).public_key()
        private_key = serialization.load_pem_private_key(provider.sp_private_key.get_secret_value().encode(), None)
        if not isinstance(private_key, rsa.RSAPrivateKey) or private_key.public_key() != public_key:
            raise ValueError
    except Exception:
        raise ValueError("Invalid SAML signing credentials") from None


@contextmanager
def _protocol_errors(code="sso_authorization_failed", status=400):
    # Parser and toolkit exceptions may contain identifiers, URLs and assertion contents.
    try:
        yield
    except Exception:
        raise SsoRejected(code, status) from None


def _request_data(url):
    target = urlsplit(url)
    return {"https": "on" if target.scheme == "https" else "off",
            "http_host": target.netloc, "script_name": target.path}


def _instant(element, key):
    value = element.attrib[key]
    if not value.endswith("Z"):
        raise ValueError
    return datetime.fromisoformat(value)


def _check_issue_time(element, now):
    if not now - timedelta(minutes=5) <= _instant(element, "IssueInstant") <= now + timedelta(seconds=60):
        raise ValueError


def _check_algorithms(root):
    # Constrain the signature profile before xmlsec runs any reference transforms.
    for signature in root.findall(".//ds:Signature", NS):
        info = signature.find("ds:SignedInfo", NS)
        reference, = info.findall("ds:Reference", NS)
        if (reference.get("URI") != "#" + signature.getparent().attrib["ID"]
                or info.find("ds:SignatureMethod", NS).get("Algorithm") not in SIGNATURE_METHODS
                or reference.find("ds:DigestMethod", NS).get("Algorithm") not in DIGEST_METHODS):
            raise ValueError
    for transform in root.findall(".//ds:Transform", NS):
        if transform.get("Algorithm") not in {
            SAML.NS_DS + "enveloped-signature", "http://www.w3.org/2001/10/xml-exc-c14n#",
            "http://www.w3.org/TR/2001/REC-xml-c14n-20010315",
        }:
            raise ValueError


def _profile(provider, assertion, subject):
    from .directory_identity import DIRECTORY_ATTRIBUTES, directory_identifier

    # SAML attribute names are literal, including dots. Only project exact requested
    # names into the shared profile shape. Never substitute an attribute for NameID.
    allowed = provider.source.allowed_attributes | {provider.display_name_field, "email", "preferred_username"}
    profile = {"nameId": subject}
    directory = {}
    for attribute in assertion.findall("saml:AttributeStatement/saml:Attribute", NS):
        name = attribute.attrib["Name"]
        if name == "nameId":
            raise ValueError
        if name not in allowed and name not in DIRECTORY_ATTRIBUTES:
            continue
        values = [v.text if len(v) == 0 else None for v in attribute.findall("saml:AttributeValue", NS)]
        if name in DIRECTORY_ATTRIBUTES:
            directory[name] = values[0] if len(values) == 1 and name not in directory else None
        if name not in allowed:
            continue
        target = profile
        *path, leaf = name.split(".")
        for part in path:
            target = target.setdefault(part, {})
            if not isinstance(target, dict):
                raise ValueError
        if leaf in target:
            raise ValueError
        target[leaf] = values[0] if len(values) == 1 else values
    return replace(verified_profile(provider, profile), directory_id=directory_identifier(provider, directory))


class SamlAdapter:
    def __init__(self, provider):
        self.provider = provider
        base = settings.WEB_ORIGIN + f"/api/sso/{provider.provider_id}"
        self.entity = base + "/metadata"
        self.acs = base + "/callback"
        self.sls = base + "/logout"
        with _protocol_errors("sso_provider_unavailable", 503):
            self.config = self._settings()

    def _settings(self):
        provider = self.provider
        signing = provider.sp_private_key is not None
        sp = {
            "entityId": self.entity, "NameIDFormat": SAML.NAMEID_PERSISTENT,
            "assertionConsumerService": {"url": self.acs, "binding": SAML.BINDING_HTTP_POST},
            "x509cert": provider.sp_certificate or "",
            "privateKey": provider.sp_private_key.get_secret_value() if signing else "",
        }
        idp = {
            "entityId": provider.idp_entity_id,
            "singleSignOnService": {"url": provider.sso_url, "binding": SAML.BINDING_HTTP_REDIRECT},
            "x509certMulti": {"signing": _current_signers(provider)},
        }
        if provider.slo_url:
            sp["singleLogoutService"] = {"url": self.sls, "binding": SAML.BINDING_HTTP_REDIRECT}
            idp["singleLogoutService"] = {"url": provider.slo_url, "binding": SAML.BINDING_HTTP_REDIRECT}
        return Settings({
            "strict": True, "debug": False, "sp": sp, "idp": idp,
            "security": {
                "wantAssertionsSigned": True, "rejectDeprecatedAlgorithm": True,
                "wantAttributeStatement": False, "requestedAuthnContext": False,
                "authnRequestsSigned": signing, "logoutResponseSigned": signing,
                "signatureAlgorithm": SAML.RSA_SHA256, "digestAlgorithm": SAML.SHA256,
                "allowSingleLabelDomains": True,
            },
        })

    def metadata(self) -> str:
        with _protocol_errors("sso_provider_unavailable", 503):
            metadata = self.config.get_sp_metadata()
            if isinstance(metadata, bytes):
                metadata = metadata.decode()
            if self.config.validate_metadata(metadata):
                raise ValueError
            return metadata

    def start(self, state: str) -> tuple[str, str]:
        with _protocol_errors():
            if not state or len(state.encode()) > 80:
                raise ValueError
            auth = Auth(_request_data(self.acs), self.config)
            url = auth.login(return_to=state)
            return url, auth.get_last_request_id()

    def _subject(self, parent):
        node, = parent.findall("saml:NameID", NS)
        if (node.get("Format") != SAML.NAMEID_PERSISTENT
                or node.get("SPNameQualifier", self.entity) != self.entity
                or node.get("NameQualifier", self.provider.idp_entity_id) != self.provider.idp_entity_id
                or not node.text.strip() or len(node.text) > 255):
            raise ValueError
        return node.text

    def verify_response(self, saml_response: str, request_id: str) -> VerifiedIdentity:
        with _protocol_errors():
            if not request_id or len(saml_response) > 1024 * 1024:
                raise ValueError
            # Response's constructor automatically decrypts encrypted assertions.
            # Reject those before exposing an SP signing key to that operation.
            encoded = b"".join(saml_response.encode("ascii").split())
            if XML.to_etree(b64decode(encoded, validate=True)).find("saml:EncryptedAssertion", NS) is not None:
                raise ValueError
            response = Response(self.config, encoded)
            root = response.get_xml_document()
            _check_algorithms(root)
            if not response.is_valid(_request_data(self.acs), request_id):
                raise ValueError
            # Strict toolkit mode still treats some fields as optional and compares
            # destinations by prefix. Require exact bindings on the verified tree.
            assertion, = root.findall("saml:Assertion", NS)
            issuer = self.provider.idp_entity_id
            if (root.get("Destination") != self.acs or root.get("InResponseTo") != request_id
                    or root.findtext("saml:Issuer", namespaces=NS) != issuer
                    or assertion.findtext("saml:Issuer", namespaces=NS) != issuer
                    or assertion.get("Version") != "2.0"):
                raise ValueError
            now = datetime.now(UTC)
            _check_issue_time(root, now)
            _check_issue_time(assertion, now)
            conditions = assertion.find("saml:Conditions", NS)
            restrictions = conditions.findall("saml:AudienceRestriction", NS)
            if not restrictions or not _instant(conditions, "NotBefore") <= now < _instant(conditions, "NotOnOrAfter"):
                raise ValueError
            for restriction in restrictions:
                if self.entity not in {a.text for a in restriction.findall("saml:Audience", NS)}:
                    raise ValueError
            subject = assertion.find("saml:Subject", NS)
            confirmation, = subject.findall("saml:SubjectConfirmation", NS)
            data = confirmation.find("saml:SubjectConfirmationData", NS)
            if (confirmation.get("Method") != SAML.CM_BEARER or data.get("Recipient") != self.acs
                    or data.get("InResponseTo") != request_id or _instant(data, "NotOnOrAfter") <= now):
                raise ValueError
            statement = assertion.find("saml:AuthnStatement", NS)
            authenticated = _instant(statement, "AuthnInstant")
            expiry = _instant(statement, "SessionNotOnOrAfter") if "SessionNotOnOrAfter" in statement.attrib else None
            session_id = statement.get("SessionIndex")
            if (authenticated > now or (expiry and expiry <= now)
                    or (session_id is not None and not session_id.strip())):
                raise ValueError
            principal = _profile(self.provider, assertion, self._subject(subject))
            return replace(principal, upstream_session_id=session_id, authenticated_at=authenticated, expires_at=expiry)

    def verify_logout(self, request) -> tuple[VerifiedLogout, str]:
        with _protocol_errors("sso_logout_invalid"):
            query = request.GET
            if (not self.provider.slo_url or request.method != "GET"
                    or set(query) - {"SAMLRequest", "RelayState", "Signature", "SigAlg"}
                    or any(len(query.getlist(key)) != 1 for key in query)
                    or not query.get("Signature") or query.get("SigAlg") not in SIGNATURE_METHODS
                    or not 0 < len(query["SAMLRequest"]) <= 16384 or len(query.get("RelayState", "").encode()) > 80):
                raise ValueError
            # Redirect signatures cover the original URL encoding. Require literal
            # names so the toolkit signs exactly the same fields Django decoded.
            raw = request.META["QUERY_STRING"]
            if {part.partition("=")[0] for part in raw.split("&")} != set(query):
                raise ValueError
            params = query.dict()
            auth = Auth({**_request_data(self.sls), "get_data": params, "query_string": raw,
                         "validate_signature_from_qs": True}, self.config)
            # Authenticate the compressed bytes before process_slo inflates the request.
            if not auth.validate_request_signature(params):
                raise ValueError
            redirect = auth.process_slo(keep_local_session=True)
            if auth.get_errors() or not redirect:
                raise ValueError
            root = XML.to_etree(auth.get_last_request_xml())
            _check_issue_time(root, datetime.now(UTC))
            if (root.tag != f"{{{SAML.NS_SAMLP}}}LogoutRequest" or root.get("Version") != "2.0"
                    or root.get("Destination") != self.sls
                    or root.findtext("saml:Issuer", namespaces=NS) != self.provider.idp_entity_id):
                raise ValueError
            indexes = root.findall("samlp:SessionIndex", NS)
            if len(indexes) > 1 or (indexes and not (indexes[0].text or "").strip()):
                raise ValueError
            return VerifiedLogout(
                self.provider.provider_id, root.attrib["ID"], subject=self._subject(root),
                upstream_session_id=indexes[0].text if indexes else None,
            ), redirect


@private_oauth_transport()
def probe_saml(provider) -> None:
    with _protocol_errors("identity_provider_connection_failed", 502):
        SamlAdapter(provider).metadata()
        with requests.Session() as session:
            session.trust_env = False
            with session.head(provider.sso_url, allow_redirects=False, timeout=(3, 5)) as response:
                if not (200 <= response.status_code < 300 or response.status_code in {302, 400, 401, 403, 405}):
                    raise ValueError
