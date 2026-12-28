"""CAS service tickets bind the browser's single-use state to the exact callback URL."""
from dataclasses import replace
import re
from urllib.parse import urlencode, urljoin
from xml.etree.ElementTree import ParseError

from cas import CASClientV2, CASClientV3
from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException
from django.conf import settings
import requests

from .identity_contract import SsoRejected, VerifiedIdentity
from .oauth_adapter import verified_profile
from .sso_logging import private_oauth_transport


_CLIENTS = {"2.0": CASClientV2, "3.0": CASClientV3}
_NS = "{http://www.yale.edu/tp/cas}"
_MAX_RESPONSE_BYTES = 64 * 1024


def _service(provider, state):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,512}", state):
        raise SsoRejected("sso_state_invalid")
    callback = settings.WEB_ORIGIN + f"/api/sso/{provider.provider_id}/callback"
    return callback + "?" + urlencode({"state": state})


def _check_response(response, **kwargs):
    # Requests can consume redirect bodies to prepare a next request even with redirects disabled.
    if response.status_code != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity":
        response.close()
        raise SsoRejected("sso_authorization_failed")


def _validate_ticket(client, ticket):
    url = urljoin(client.server_url, client.url_suffix)
    with client.session.get(
        url, params={"ticket": ticket, "service": client.service_url}, timeout=(3, 5),
        stream=True, allow_redirects=False, hooks={"response": _check_response},
        headers={"Accept-Encoding": "identity", "Accept": "application/xml, text/xml"},
    ) as response:
        body = bytearray()
        for chunk in response.iter_content(8192):
            if len(body) + len(chunk) > _MAX_RESPONSE_BYTES:
                raise SsoRejected("sso_authorization_failed")
            body.extend(chunk)
    return fromstring(body.decode("utf-8"), forbid_dtd=True)


def _profile(client, root):
    # python-cas's default verifier logs the full XML and accepts suffix matches.
    # Require one unambiguous success before using its multivalue attribute parser.
    if (root.tag != _NS + "serviceResponse" or len(root) != 1
            or root[0].tag != _NS + "authenticationSuccess"):
        raise SsoRejected("sso_authorization_failed")
    success = root[0]
    if (len(success) not in (1, 2) or success[0].tag != _NS + "user" or len(success[0])
            or (len(success) == 2 and success[1].tag != _NS + "attributes")):
        raise SsoRejected("sso_authorization_failed")
    for node in root.iter():
        if node.attrib or (node.tail or "").strip() or (len(node) and (node.text or "").strip()):
            raise SsoRejected("sso_authorization_failed")
    profile = {}
    if len(success) == 2:
        attributes = success[1]
        if (attributes.text or "").strip() or any(len(item) or not item.tag.startswith(_NS) for item in attributes):
            raise SsoRejected("sso_authorization_failed")
        profile = client.parse_attributes_xml_element(attributes)
    profile["user"] = success[0].text
    return profile


@private_oauth_transport()
def probe_cas(provider):
    """Check both endpoints without sending any service, ticket or browser credentials."""
    try:
        for suffix in ("login", _CLIENTS[provider.cas_version].url_suffix):
            with requests.Session() as session:
                session.trust_env = False
                with session.head(urljoin(provider.server_url, suffix), allow_redirects=False, timeout=(3, 5)) as response:
                    if 200 <= response.status_code < 300 or response.status_code in {400, 401, 403, 405}:
                        continue
                    raise SsoRejected("identity_provider_connection_failed", 502)
    except (requests.RequestException, OSError, ValueError):
        raise SsoRejected("identity_provider_connection_failed", 502) from None


class CasAdapter:
    def __init__(self, provider):
        self.provider = provider
        self.client_type = _CLIENTS[provider.cas_version]

    def authorize(self, request, state) -> str:
        with requests.Session() as session:
            return self.client_type(
                server_url=self.provider.server_url, service_url=_service(self.provider, state), session=session,
            ).get_login_url()

    @private_oauth_transport()
    def verify(self, request) -> VerifiedIdentity:
        query = request.GET
        if (request.method != "GET" or set(query) != {"ticket", "state"}
                or len(query.getlist("ticket")) != 1 or len(query.getlist("state")) != 1
                or not re.fullmatch(r"ST-[A-Za-z0-9._~-]{1,2045}", query["ticket"])):
            raise SsoRejected("sso_state_invalid")
        ticket = query["ticket"]
        with requests.Session() as session:
            session.trust_env = False
            client = self.client_type(
                server_url=self.provider.server_url, service_url=_service(self.provider, query["state"]), session=session,
            )
            try:
                root = _validate_ticket(client, ticket)
            except (requests.RequestException, OSError, ParseError, DefusedXmlException, ValueError):
                raise SsoRejected("sso_authorization_failed") from None
            identity = verified_profile(self.provider, _profile(client, root))
        return replace(identity, upstream_session_id=ticket)

    def discard(self, request):
        """The authorization attempt owns the entire state. CAS has no additional session data."""
