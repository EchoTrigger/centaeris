"""OpenID Connect authorization code flow and back-channel logout."""
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from urllib.parse import urlsplit

import requests
from authlib.integrations.django_client import OAuth
from django.conf import settings
from django.utils import timezone
from joserfc import jwt
from joserfc.errors import InvalidKeyIdError
from joserfc.jwk import KeySet

from .identity_contract import SsoRejected, VerifiedIdentity, VerifiedLogout
from .oauth_adapter import verified_profile
from .protocol_config import endpoint
from .sso_logging import private_oauth_transport


_SIGNING_ALGORITHMS = {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"}
_LOGOUT_EVENT = "http://schemas.openid.net/event/backchannel-logout"
_TIMEOUT = (3, 5)


@contextmanager
def _exchange(code="sso_authorization_failed", status=400):
    with private_oauth_transport():
        try:
            yield
        except SsoRejected:
            raise
        except Exception:
            # Errors from the transport and JOSE can contain credentials or raw claims.
            raise SsoRejected(code, status) from None


def _require_success(response, **kwargs):
    if response.status_code != 200:
        response.close()
        raise ValueError


def _origin(url):
    parts = urlsplit(endpoint(url))
    return parts.hostname, parts.port or 443


def _values(document, name):
    values = document[name]
    if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
        raise ValueError
    return set(values)


def _discover(provider):
    origins = {_origin(provider.issuer), *map(_origin, provider.trusted_origins)}
    url = provider.issuer.rstrip("/") + "/.well-known/openid-configuration"
    with requests.Session() as session:
        session.trust_env = False
        with session.get(url, allow_redirects=False, timeout=_TIMEOUT) as response:
            _require_success(response)
            document = response.json()
    if (document["issuer"] != provider.issuer or "code" not in _values(document, "response_types_supported")
            or not _values(document, "subject_types_supported").intersection({"public", "pairwise"})):
        raise ValueError
    for field, expected in (
        ("grant_types_supported", "authorization_code"),
        ("code_challenge_methods_supported", "S256"),
        ("token_endpoint_auth_methods_supported", provider.token_endpoint_auth_method),
        ("scopes_supported", "openid"),
    ):
        if field in document and expected not in _values(document, field):
            raise ValueError
    algorithms = _SIGNING_ALGORITHMS & _values(document, "id_token_signing_alg_values_supported")
    require_iss = document.get("authorization_response_iss_parameter_supported", False)
    if "RS256" not in algorithms or type(require_iss) is not bool:
        raise ValueError
    # Authlib merges metadata into client kwargs. Never forward arbitrary discovery fields.
    metadata = {"issuer": provider.issuer, "id_token_signing_alg_values_supported": sorted(algorithms),
                "authorization_response_iss_parameter_supported": require_iss}
    for name in ("authorization_endpoint", "token_endpoint", "jwks_uri", "userinfo_endpoint"):
        if name == "userinfo_endpoint" and name not in document:
            continue
        if _origin(document[name]) not in origins:
            raise ValueError
        metadata[name] = document[name]
    return metadata


def _claim_options(provider):
    return {"iss": {"essential": True, "value": provider.issuer},
            "aud": {"essential": True, "value": provider.client_id},
            "iat": {"essential": True}, "exp": {"essential": True}}


def _identifier(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 255 or "\x00" in value:
        raise ValueError
    return value


def _check_claims(claims):
    for name in ("iat", "exp", "nbf", "auth_time"):
        if name in claims and type(claims[name]) is not int:
            raise ValueError
    now = timezone.now()
    # An exchanged token or logout notice must be fresh within the ten-minute sign-in window.
    if (datetime.fromtimestamp(claims["exp"], UTC) <= now or claims["iat"] < now.timestamp() - 600
            or claims.get("auth_time", 0) > claims["iat"]):
        raise ValueError
    for name in ("sub", "sid"):
        if name in claims:
            _identifier(claims[name])


class OidcAdapter:
    def __init__(self, provider):
        self.provider = provider
        self.client = OAuth().register(
            provider.provider_id, client_id=provider.client_id,
            client_secret=provider.client_secret.get_secret_value(), client_kwargs={
                "scope": provider.scope, "code_challenge_method": "S256",
                "token_endpoint_auth_method": provider.token_endpoint_auth_method,
                "trust_env": False, "default_timeout": _TIMEOUT, "max_redirects": 0,
                "hooks": {"response": [_require_success]},
            })

    def prepare(self):
        """Discover before taking the authorization attempt's database lock."""
        if not self.client.server_metadata:
            with _exchange():
                self.client.server_metadata.update(_discover(self.provider))
        return self

    def authorize(self, request, state) -> str:
        self.prepare()
        with _exchange():
            callback = settings.WEB_ORIGIN + f"/api/sso/{self.provider.provider_id}/callback"
            response = self.client.authorize_redirect(request, callback, state=state)
            return response["Location"]

    def verify(self, request) -> VerifiedIdentity:
        from .directory_identity import directory_identifier

        query = request.GET
        if "error" in query:
            code = "sso_cancelled" if query.getlist("error") == ["access_denied"] else "sso_authorization_failed"
            raise SsoRejected(code)
        if (request.method != "GET" or len(query.getlist("code")) != 1 or not query["code"]
                or len(query.getlist("state")) != 1 or not query["state"]
                or ("iss" in query and query.getlist("iss") != [self.provider.issuer])):
            raise SsoRejected("sso_state_invalid")
        data = self.client.framework.get_state_data(request.session, query["state"])
        if not data or not all(data.get(name) for name in ("nonce", "code_verifier", "redirect_uri")):
            raise SsoRejected("sso_state_invalid")
        self.prepare()
        if self.client.server_metadata["authorization_response_iss_parameter_supported"] and "iss" not in query:
            raise SsoRejected("sso_state_invalid")
        with _exchange():
            token = self.client.authorize_access_token(
                request, claims_options=_claim_options(self.provider), leeway=0)
            if (not token.get("id_token") or not isinstance(token.get("access_token"), str)
                    or not token["access_token"] or token["token_type"].lower() != "bearer"):
                raise ValueError
            claims = token["userinfo"]
            _check_claims(claims)
            if "events" in claims:
                raise ValueError
            profile = dict(claims)
            if "userinfo_endpoint" in self.client.server_metadata:
                userinfo = self.client.userinfo(token=token)
                _check_claims(claims)
                if userinfo.get("sub") != claims["sub"]:
                    raise ValueError
                profile = {**userinfo, **claims}
            identity = verified_profile(self.provider, profile)
            return replace(identity, upstream_session_id=claims.get("sid"),
                           directory_id=directory_identifier(self.provider, claims),
                           authenticated_at=datetime.fromtimestamp(claims.get("auth_time", claims["iat"]), UTC))

    def discard(self, request):
        self.client.framework.clear_state_data(request.session, request.GET["state"])


def probe_oidc(provider) -> None:
    with _exchange("identity_provider_connection_failed", 502):
        client = OidcAdapter(provider).client
        client.server_metadata.update(_discover(provider))
        KeySet.import_key_set(client.fetch_jwk_set())


def verify_logout(provider, token: str) -> VerifiedLogout:
    with _exchange("sso_logout_invalid"):
        if not isinstance(token, str) or token.count(".") != 2 or len(token) > 131072:
            raise ValueError
        client = OidcAdapter(provider).client
        metadata = _discover(provider)
        client.server_metadata.update(metadata)
        algorithms = metadata["id_token_signing_alg_values_supported"]
        keys = KeySet.import_key_set(client.fetch_jwk_set())
        try:
            signed = jwt.decode(token, keys, algorithms=algorithms)
        except InvalidKeyIdError:
            keys = KeySet.import_key_set(client.fetch_jwk_set(force=True))
            signed = jwt.decode(token, keys, algorithms=algorithms)
        claims = signed.claims
        jwt.JWTClaimsRegistry(**_claim_options(provider)).validate(claims)
        _check_claims(claims)
        if (signed.header.get("typ", "JWT") not in {"JWT", "logout+jwt"} or "nonce" in claims
                or not isinstance(claims["events"][_LOGOUT_EVENT], dict)
                or not ("sub" in claims or "sid" in claims)):
            raise ValueError
        return VerifiedLogout(provider_id=provider.provider_id, notification_id=_identifier(claims["jti"]),
                              upstream_session_id=claims.get("sid"), subject=claims.get("sub"))
