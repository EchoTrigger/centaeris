"""Authlib OAuth authorization code flow. The profile stays inside this adapter."""
import requests
from authlib.integrations.django_client import OAuth
from django.conf import settings

from .identity_contract import SsoRejected, VerifiedIdentity, attribute_value, public_identity_label
from .sso_logging import private_oauth_transport


_MISSING = object()


def profile_value(profile, field):
    for part in field.split("."):
        if not isinstance(profile, dict):
            return None
        if part not in profile:
            return _MISSING
        profile = profile[part]
    return profile


def verified_profile(provider, profile):
    raw_subject = profile_value(profile, provider.subject_field)
    if isinstance(raw_subject, bool) or not isinstance(raw_subject, (str, int)):
        raise SsoRejected("sso_profile_invalid")
    subject = str(raw_subject)
    name = profile_value(profile, provider.display_name_field)
    name = name if isinstance(name, str) else ""
    if not subject.strip() or len(subject) > 255 or "\x00" in subject or "\x00" in name:
        raise SsoRejected("sso_profile_invalid")
    # Contact and display hints never identify an account or establish an email address.
    source = provider.source
    mode = source.provisioning_mode
    email = profile_value(profile, "email")
    email = email if isinstance(email, str) else ""
    login_name = profile_value(profile, "preferred_username") if mode == "approval" else None
    login_name = login_name if isinstance(login_name, str) and "\x00" not in login_name else ""
    attributes = []
    invalid = set()
    for path in sorted(source.allowed_attributes):
        raw = profile_value(profile, path)
        if raw is _MISSING:
            continue
        value = attribute_value(raw)
        if value is None:
            invalid.add(path)
        else:
            attributes.append((path, value))
    return VerifiedIdentity(
        provider_id=provider.provider_id, subject=subject, display_name=public_identity_label(name, subject, email),
        capabilities=frozenset({"login", "link"}),
        attributes=tuple(attributes), invalid_attributes=frozenset(invalid),
        email_hint=email if mode != "linkOnly" else "",
        login_name=public_identity_label(login_name, subject, email),
    )


def reject_redirects(response, **kwargs):
    if 300 <= response.status_code < 400:
        raise SsoRejected("sso_authorization_failed")


@private_oauth_transport()
def probe_provider(provider):
    """HEAD checks reachability without sending credentials, codes, or cookies."""
    for field in ("authorize_url", "token_url", "userinfo_url"):
        url = getattr(provider, field)
        try:
            with requests.Session() as session:
                session.trust_env = False
                with session.head(url, allow_redirects=False, timeout=(3, 5)) as response:
                    status = response.status_code
                    if 200 <= status < 300 or status in {400, 401, 403, 405}:
                        continue
                    if field == "authorize_url" and status == 302:
                        continue
                    # GitHub's token endpoint only serves POST. Its public HEAD returns
                    # 404 even for a valid registration. Never send a grant during a probe.
                    if field == "token_url" and status == 404 and url == "https://github.com/login/oauth/access_token":
                        continue
        except (requests.RequestException, OSError):
            pass
        raise SsoRejected("identity_provider_connection_failed", 502)


class OAuthAdapter:
    def __init__(self, provider):
        self.provider = provider
        self.client = OAuth().register(
            provider.provider_id, client_id=provider.client_id,
            client_secret=provider.client_secret.get_secret_value(), authorize_url=provider.authorize_url,
            access_token_url=provider.token_url, client_kwargs={
                "scope": provider.scope, "code_challenge_method": "S256",
                "token_endpoint_auth_method": provider.token_endpoint_auth_method, "default_timeout": 10,
                "trust_env": provider.source.owner == "deployment",
                "max_redirects": 0, "hooks": {"response": [reject_redirects]},
            })

    @private_oauth_transport()
    def authorize(self, request, state):
        response = self.client.authorize_redirect(
            request, settings.WEB_ORIGIN + f"/api/sso/{self.provider.provider_id}/callback", state=state)
        return response["Location"]

    @private_oauth_transport()
    def verify(self, request):
        if request.GET.get("error"):
            code = "sso_cancelled" if request.GET.get("error") == "access_denied" else "sso_authorization_failed"
            raise SsoRejected(code)
        if len(request.GET.getlist("code")) != 1 or not request.GET["code"]:
            raise SsoRejected("sso_state_invalid")
        token = self.client.authorize_access_token(request)
        result = self.client.get(self.provider.userinfo_url, token=token)
        result.raise_for_status()
        return verified_profile(self.provider, result.json())

    def discard(self, request):
        self.client.framework.clear_state_data(request.session, request.GET["state"])
